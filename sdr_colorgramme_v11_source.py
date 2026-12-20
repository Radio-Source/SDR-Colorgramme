import sys
import os
import configparser
import subprocess
import threading
import time
import calendar
from pathlib import Path
from collections import deque
from datetime import datetime, timezone
import numpy as np
import pyaudio
from scipy.signal import butter, lfilter

from PyQt5 import QtCore, QtWidgets
from PyQt5 import QtGui
from PyQt5.QtWidgets import QPushButton
import pyqtgraph as pg
import pyqtgraph.exporters

from PIL import Image, ImageDraw, ImageFont

# Pierre Terrier 2026 - no copyleft or copyright I don't care 

def get_base_path():
    """Returns the reference folder, whether running as a Python script or a PyInstaller executable."""
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    else:
        return Path(__file__).resolve().parent


# Total redirection of the error channel (stderr) to hide low-level noise (ALSA/JACK/PortAudio)
if os.name != 'nt':
    try:
        original_stderr = sys.stderr.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, original_stderr)
        os.close(devnull)
    except Exception:
        pass

AUDIO_RATE = 22050  


class ConsoleRedirector(QtCore.QObject):
    print_signal = QtCore.pyqtSignal(str)

    def __init__(self, widget):
        super().__init__()
        self.widget = widget
        self.print_signal.connect(self.append_text)

    def write(self, text):
        if text.strip():
            self.print_signal.emit(text)

    def flush(self):
        pass

    @QtCore.pyqtSlot(str)
    def append_text(self, text):
        self.widget.appendPlainText(text)
        if self.widget.blockCount() > 200:
            cursor = self.widget.textCursor()
            cursor.movePosition(cursor.Start)
            cursor.select(cursor.LineUnderCursor)
            cursor.removeSelectedText()
            cursor.deleteChar()


class SDRApp(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("SDR Colorgramme v 1.1")
        self.resize(1320, 950)

        self.is_running = False
        self.process = None
        self.audio_stream = None
        self.pyaudio_instance = None
        self.thread = None
        self.is_audio_enabled = False

        # Base folder (executable or script)
        self.base_dir = get_base_path()

        # Configuration file path
        self.config_filename = self.base_dir / "CONFIG.INI"

        # --- OBSERVER & RMOB INITIALIZATION ---
        now_dt = datetime.now(timezone.utc)
        self.observer_filename = self.base_dir / "OBSERVER.INI"
        self.observer_data = self.load_observer_ini()
        self.verify_or_create_initial_rmob(now_dt.year, now_dt.month)
                
        self.calibration_duration = 3.0
        self.start_time = 0
        self.fixed_levels = None

        self.fft_size = 65536  
        self._updating_freqs = False

        self.fwhm_history = deque(maxlen=200)
        self.noise_history = deque(maxlen=200)
        
        self.threshold_auto_set = False  
        self.last_rmob_slice = -1
                
        self.meteor_count = 0
        self.was_above_threshold = False  
        self.lockout_end_time = 0.0       
        self.last_reset_hour = now_dt.hour  

        self.capture_dir = self.base_dir / "meteors_captures"
        os.makedirs(self.capture_dir, exist_ok=True)
            
        self.waterfall_capture_dir = self.base_dir / "waterfall_captures"
        os.makedirs(self.waterfall_capture_dir, exist_ok=True)

        self.pending_waterfall_capture = False
        self.lines_since_detection = 0
        self.target_lines_delay = 100

        # --- UI CREATION ---
        self.init_ui()

        # --- POST-UI DATA LOADING & INITIAL PLOTS ---
        config_existing = self.load_parameters_from_ini()

        file_name = self.base_dir / f"{self.observer_data.get('NAME', 'User')}_{now_dt.month:02d}{now_dt.year}rmob.txt"
        self.matrix = self.load_or_create_rmob_matrix(Path(file_name), now_dt.year, now_dt.month)
        
        cell_value = self.matrix.get((now_dt.day, now_dt.hour))
        self.meteor_count = cell_value if cell_value is not None else 0
        self.meteor_count_display.setText(str(self.meteor_count))
        
        self.search_max() 
        self.draw_chart()       

        if not self.config_filename.exists():
            from PyQt5.QtWidgets import QMessageBox
            reply = QMessageBox.question(
                self, 
                "First Launch", 
                "It seems this is your first launch !.\n\nWould you like to open the documentation (PDF) to help you with the setup?",
                QMessageBox.Yes | QMessageBox.No, 
                QMessageBox.Yes
            )
            if reply == QMessageBox.Yes:
                self.open_help_doc()
                
        if config_existing:
            self.start_receiver()

    def init_ui(self):
        central_widget = QtWidgets.QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QtWidgets.QVBoxLayout(central_widget)
        
        icon_path = self.base_dir / "sdrcolor.ico"
        if icon_path.exists():
            self.setWindowIcon(QtGui.QIcon(str(icon_path)))

        controls_layout = QtWidgets.QHBoxLayout()

        controls_layout.addWidget(QtWidgets.QLabel("Min (MHz):"))
        self.freq_min_spin = QtWidgets.QDoubleSpinBox()
        self.freq_min_spin.setRange(50.0, 2000.0)
        self.freq_min_spin.setDecimals(4)
        self.freq_min_spin.setSingleStep(0.001)
        self.freq_min_spin.setValue(143.046)
        self.freq_min_spin.valueChanged.connect(self.on_freq_changed)
        controls_layout.addWidget(self.freq_min_spin)

        controls_layout.addSpacing(5)

        controls_layout.addWidget(QtWidgets.QLabel("Max (MHz):"))
        self.freq_max_spin = QtWidgets.QDoubleSpinBox()
        self.freq_max_spin.setRange(50.0, 2000.0)
        self.freq_max_spin.setDecimals(4)
        self.freq_max_spin.setSingleStep(0.001)
        self.freq_max_spin.setValue(143.056)
        self.freq_max_spin.valueChanged.connect(self.on_freq_changed)
        controls_layout.addWidget(self.freq_max_spin)

        controls_layout.addSpacing(10)

        controls_layout.addWidget(QtWidgets.QLabel("BW (kHz):"))
        self.bp_spin = QtWidgets.QDoubleSpinBox()
        self.bp_spin.setRange(1.0, 1000.0)
        self.bp_spin.setDecimals(1)
        self.bp_spin.setSingleStep(1.0)
        self.bp_spin.setValue(10.0)
        self.bp_spin.valueChanged.connect(self.on_bp_changed)
        controls_layout.addWidget(self.bp_spin)

        controls_layout.addWidget(QtWidgets.QLabel("FFT Res:"))
        self.res_display = QtWidgets.QLineEdit()
        self.res_display.setFixedWidth(75)
        self.res_display.setReadOnly(True)
        controls_layout.addWidget(self.res_display)

        controls_layout.addSpacing(10)

        controls_layout.addWidget(QtWidgets.QLabel("SR:"))
        self.sr_combo = QtWidgets.QComboBox()
        self.sr_options = [
            ("1.024 MS/s", 1024000), ("1.400 MS/s", 1400000),
            ("2.048 MS/s", 2048000), ("2.400 MS/s", 2400000),
            ("2.800 MS/s", 2800000), ("3.200 MS/s", 3200000)
        ]
        for name, val in self.sr_options:
            self.sr_combo.addItem(name, val)
        self.sr_combo.setCurrentIndex(0)
        self.sr_combo.currentIndexChanged.connect(self.update_info_labels)
        controls_layout.addWidget(self.sr_combo)

        controls_layout.addSpacing(10)

        controls_layout.addWidget(QtWidgets.QLabel("Gain:"))
        self.gain_spin = QtWidgets.QSpinBox()
        self.gain_spin.setRange(0, 50)
        self.gain_spin.setValue(40)
        controls_layout.addWidget(self.gain_spin)

        controls_layout.addSpacing(10)

        # --- NEW AUDIO CHECKBOX ---
        self.audio_checkbox = QtWidgets.QCheckBox("Audio")
        self.audio_checkbox.setChecked(False)
        self.audio_checkbox.setToolTip("Enable audio (BFO 1kHz)")
        # Connect the click to update the variable
        self.audio_checkbox.stateChanged.connect(self.on_audio_toggled) 
        controls_layout.addWidget(self.audio_checkbox)

        controls_layout.addSpacing(10)

        self.start_btn = QtWidgets.QPushButton("Start")
        self.start_btn.clicked.connect(self.start_receiver)
        controls_layout.addWidget(self.start_btn)

        self.stop_btn = QtWidgets.QPushButton("Stop")
        self.stop_btn.clicked.connect(self.stop_receiver)
        self.stop_btn.setEnabled(False)
        controls_layout.addWidget(self.stop_btn)

        self.recal_btn = QtWidgets.QPushButton("Reset Levels")
        self.recal_btn.clicked.connect(self.reset_levels)
        self.recal_btn.setEnabled(False)
        controls_layout.addWidget(self.recal_btn)

        self.save_config_btn = QtWidgets.QPushButton("Save CONFIG")
        self.save_config_btn.clicked.connect(self.save_config_ini)
        controls_layout.addWidget(self.save_config_btn)

        self.observer_btn = QPushButton("Observer", self)
        self.observer_btn.clicked.connect(self.open_observer_dialog)
        controls_layout.addWidget(self.observer_btn)

        self.help_btn = QPushButton("?")
        self.help_btn.setFixedWidth(30)
        self.help_btn.setToolTip("Open documentation (Help)")
        self.help_btn.clicked.connect(self.open_help_doc)
        controls_layout.addWidget(self.help_btn)
        
        controls_layout.addStretch()
        main_layout.addLayout(controls_layout)

        pg.setConfigOptions(antialias=True)

        fft_group = QtWidgets.QGroupBox("RF Spectrum (FFT)")
        fft_layout = QtWidgets.QVBoxLayout(fft_group)
        
        self.fft_widget = pg.PlotWidget()
        self.fft_widget.setLabel('left', 'Intensity', units='dB')
        self.fft_widget.setLabel('bottom', 'Frequency', units='MHz')
        self.fft_widget.showGrid(x=True, y=True)
        self.fft_widget.setYRange(0, 40, padding=0)
        
        self.fft_curve = self.fft_widget.plot(pen='y')
        self.fft_alert_curve = self.fft_widget.plot(pen=pg.mkPen('r', width=3))

        self.median_line = pg.InfiniteLine(angle=0, movable=False, pen=pg.mkPen('#00FFFF', style=QtCore.Qt.DashLine))
        self.fft_widget.addItem(self.median_line)

        self.detection_level_line = pg.InfiniteLine(angle=0, movable=True, pen=pg.mkPen('g', style=QtCore.Qt.DashLine))
        self.detection_level_line.setValue(25.0)
        self.detection_level_line.sigPositionChanged.connect(self.on_detection_line_moved)
        self.fft_widget.addItem(self.detection_level_line)

        self.powerful_threshold_line = pg.InfiniteLine(angle=0, movable=False, pen=pg.mkPen('r', style=QtCore.Qt.DashLine))
        self.powerful_threshold_line.setValue(50.0)
        self.fft_widget.addItem(self.powerful_threshold_line)
        
        fft_layout.addWidget(self.fft_widget)

        fft_controls_layout = QtWidgets.QHBoxLayout()
        
        fft_controls_layout.addWidget(QtWidgets.QLabel("Span (dB):"))
        self.fft_span_spin = QtWidgets.QSpinBox()
        self.fft_span_spin.setRange(10, 200)
        self.fft_span_spin.setValue(80)
        self.fft_span_spin.setSingleStep(5)
        self.fft_span_spin.valueChanged.connect(self.update_fft_y_range)
        fft_controls_layout.addWidget(self.fft_span_spin)

        fft_controls_layout.addSpacing(15)
        fft_controls_layout.addWidget(QtWidgets.QLabel("Y Center:"))
        self.fft_center_spin = QtWidgets.QDoubleSpinBox()
        self.fft_center_spin.setRange(-50.0, 150.0)
        self.fft_center_spin.setDecimals(1)
        self.fft_center_spin.setSingleStep(1.0)
        self.fft_center_spin.setValue(10.0)
        self.fft_center_spin.setFixedWidth(70)
        self.fft_center_spin.valueChanged.connect(self.update_fft_y_range)
        fft_controls_layout.addWidget(self.fft_center_spin)

        self.fft_center_lbl = QtWidgets.QLabel("20 dB")
        self.fft_center_lbl.setFixedWidth(50)
        fft_controls_layout.addWidget(self.fft_center_lbl)

        fft_controls_layout.addSpacing(15)
        fft_controls_layout.addWidget(QtWidgets.QLabel("Detection Threshold (dB):"))
        self.detection_spin = QtWidgets.QDoubleSpinBox()
        self.detection_spin.setRange(-50.0, 200.0)
        self.detection_spin.setDecimals(1)
        self.detection_spin.setSingleStep(0.5)
        self.detection_spin.setValue(25.0)
        self.detection_spin.setFixedWidth(70)
        self.detection_spin.valueChanged.connect(self.on_detection_spin_changed)
        fft_controls_layout.addWidget(self.detection_spin)

        fft_controls_layout.addSpacing(10)
        fft_controls_layout.addWidget(QtWidgets.QLabel("Med FWHM:"))
        self.med_fwhm_display = QtWidgets.QLineEdit()
        self.med_fwhm_display.setFixedWidth(45)
        self.med_fwhm_display.setReadOnly(True)
        self.med_fwhm_display.setText("---")
        fft_controls_layout.addWidget(self.med_fwhm_display)

        fft_controls_layout.addSpacing(10)
        fft_controls_layout.addWidget(QtWidgets.QLabel("FWHM:"))
        self.fwhm_display = QtWidgets.QLineEdit()
        self.fwhm_display.setFixedWidth(45)
        self.fwhm_display.setReadOnly(True)
        self.fwhm_display.setText("---")
        fft_controls_layout.addWidget(self.fwhm_display)

        fft_controls_layout.addSpacing(10)
        fft_controls_layout.addWidget(QtWidgets.QLabel("FWHM Threshold:"))
        self.threshold_spin = QtWidgets.QSpinBox()
        self.threshold_spin.setRange(1, 100)
        self.threshold_spin.setValue(1)
        self.threshold_spin.setEnabled(False)
        self.threshold_spin.setFixedWidth(55)
        fft_controls_layout.addWidget(self.threshold_spin)

        # --- NEW SETTING: Max Power Coeff ---
        fft_controls_layout.addSpacing(10)
        fft_controls_layout.addWidget(QtWidgets.QLabel("Max Power Coeff:"))
        self.coeff_power_spin = QtWidgets.QDoubleSpinBox()
        self.coeff_power_spin.setRange(0.5, 5.0)
        self.coeff_power_spin.setDecimals(1)
        self.coeff_power_spin.setSingleStep(0.1)
        self.coeff_power_spin.setValue(1.5)
        self.coeff_power_spin.setFixedWidth(60)
        fft_controls_layout.addWidget(self.coeff_power_spin)
        self.coeff_power_max = 1.5

        fft_controls_layout.addSpacing(10)
        fft_controls_layout.addWidget(QtWidgets.QLabel("px max:"))
        self.px_max_display = QtWidgets.QLineEdit()
        self.px_max_display.setFixedWidth(45)
        self.px_max_display.setReadOnly(True)
        self.px_max_display.setText("---")
        fft_controls_layout.addWidget(self.px_max_display)

        fft_controls_layout.addSpacing(10)
        fft_controls_layout.addWidget(QtWidgets.QLabel("px Max Threshold:"))
        self.px_max_threshold_spin = QtWidgets.QSpinBox()
        self.px_max_threshold_spin.setRange(1, 1000)
        self.px_max_threshold_spin.setValue(80)
        self.px_max_threshold_spin.setFixedWidth(60)
        fft_controls_layout.addWidget(self.px_max_threshold_spin)

        fft_controls_layout.addSpacing(10)
        fft_controls_layout.addWidget(QtWidgets.QLabel("Meteors Count:"))
        self.meteor_count_display = QtWidgets.QLineEdit()
        self.meteor_count_display.setFixedWidth(50)
        self.meteor_count_display.setReadOnly(True)
        self.meteor_count_display.setText("0")
        fft_controls_layout.addWidget(self.meteor_count_display)

        fft_controls_layout.addStretch()
        fft_layout.addLayout(fft_controls_layout)
        main_layout.addWidget(fft_group, stretch=1)

        led_style = """
            QLineEdit {
                background-color: #1E1E1E; 
                color: #FFB000; 
                font-weight: bold; 
                font-family: Consolas, monospace;
                border: 1px solid #444444;
                border-radius: 3px;
            }
        """
        self.med_fwhm_display.setStyleSheet(led_style)
        self.fwhm_display.setStyleSheet(led_style)
        self.px_max_display.setStyleSheet(led_style)
        self.meteor_count_display.setStyleSheet(led_style)

        waterfall_group = QtWidgets.QGroupBox("RF Waterfall")
        waterfall_layout = QtWidgets.QVBoxLayout(waterfall_group)
        waterfall_layout.setContentsMargins(0, 0, 0, 0)
        
        self.waterfall_widget = pg.PlotWidget()
        self.waterfall_widget.setLabel('left', 'Time')
        self.waterfall_widget.setLabel('bottom', 'Frequency', units='MHz')
        
        self.waterfall_img = pg.ImageItem()
        self.waterfall_widget.addItem(self.waterfall_img)
        waterfall_layout.addWidget(self.waterfall_widget)
        main_layout.addWidget(waterfall_group, stretch=2)

        custom_pos = [0.0, 0.1, 0.25, 0.4, 0.55, 0.7, 0.85, 1.0]
        custom_color = [
            (0, 0, 0), (0, 0, 120), (0, 0, 255), (0, 200, 255),
            (0, 255, 0), (255, 255, 0), (255, 128, 0), (255, 0, 0)
        ]
        colormap = pg.ColorMap(custom_pos, custom_color)
        self.waterfall_img.setLookupTable(colormap.getLookupTable(0.0, 1.0, 256))

        self.waterfall_history_size = 200
        self.waterfall_data = np.zeros((self.waterfall_history_size, self.fft_size))
        self.last_waterfall_line_time = 0.0
        self.line_interval = 0.15

        self.console_widget = QtWidgets.QPlainTextEdit()
        self.console_widget.setReadOnly(True)
        self.console_widget.setMaximumHeight(85)
        self.console_widget.setStyleSheet("background-color: black; color: #00FF00; font-family: Consolas, monospace; font-size: 9pt;")
        main_layout.addWidget(self.console_widget)

        self.redirector = ConsoleRedirector(self.console_widget)
        sys.stdout = self.redirector
        
        self.update_info_labels()

    def on_audio_toggled(self, state):
        self.is_audio_enabled = (state == QtCore.Qt.Checked)

    def load_parameters_from_ini(self):
        config_path = self.config_filename
        if not config_path.exists():
            print("[INFO] No CONFIG.INI file found, calibration will be performed.")
            self.threshold_auto_set = False
            return False

        config = configparser.ConfigParser()
        try:
            config.read(config_path, encoding="utf-8")
            
            if 'SDR_SETTINGS' in config:
                settings = config['SDR_SETTINGS']
                
                if 'freq_min' in settings and hasattr(self, 'freq_min_spin'):
                    self.freq_min_spin.setValue(float(settings['freq_min']))
                if 'freq_max' in settings and hasattr(self, 'freq_max_spin'):
                    self.freq_max_spin.setValue(float(settings['freq_max']))
                if 'bandwidth_khz' in settings and hasattr(self, 'bp_spin'):
                    self.bp_spin.setValue(float(settings['bandwidth_khz']))
                if 'sample_rate' in settings and hasattr(self, 'sr_combo'):
                    sr_val = int(settings['sample_rate'])
                    index = self.sr_combo.findData(sr_val)
                    if index != -1:
                        self.sr_combo.setCurrentIndex(index)
                if 'gain' in settings and hasattr(self, 'gain_spin'):
                    self.gain_spin.setValue(int(settings['gain']))
                if 'detection_spin' in settings and hasattr(self, 'detection_spin'):
                    val = float(settings['detection_spin'])
                    self.detection_spin.setValue(val)
                    self.detection_level_line.setValue(val)
                if 'threshold_spin' in settings and hasattr(self, 'threshold_spin'):
                    self.threshold_spin.setValue(int(settings['threshold_spin']))
                    self.threshold_spin.setEnabled(True)

                if 'fft_span' in settings and hasattr(self, 'fft_span_spin'):
                    self.fft_span_spin.setValue(int(settings['fft_span']))

                if 'fft_center' in settings and hasattr(self, 'fft_center_spin'):
                    center_val = float(settings['fft_center'])
                    self.fft_center_spin.setValue(center_val)                    
                
                if 'px_max_threshold' in settings and hasattr(self, 'px_max_threshold_spin'):
                    self.px_max_threshold_spin.setValue(int(settings['px_max_threshold']))

                # --- LOADING THE COEFF ---
                if 'coeff_power_max' in settings and hasattr(self, 'coeff_power_spin'):
                    self.coeff_power_spin.setValue(float(settings['coeff_power_max']))
                
                # --- LOADING AUDIO STATE ---
                if 'audio_enabled' in settings and hasattr(self, 'audio_checkbox'):
                    self.audio_checkbox.setChecked(settings.getboolean('audio_enabled', False))
                                    
                if hasattr(self, 'update_fft_y_range'):
                    self.update_fft_y_range()

                self.threshold_auto_set = True
                print(f"[INFO] All parameters loaded successfully from {config_path.absolute()} (Calibration skipped).")
                return True
            else:
                self.threshold_auto_set = False
                return False
        except Exception as e:
            print(f"[ERROR] Error reading CONFIG.INI file: {e}")
            self.threshold_auto_set = False
            return False

    def save_config_ini(self):
        config_path = self.config_filename
        try:
            config = configparser.ConfigParser()
            config['SDR_SETTINGS'] = {
                'freq_min': str(self.freq_min_spin.value()),
                'freq_max': str(self.freq_max_spin.value()),
                'bandwidth_khz': str(self.bp_spin.value()),
                'sample_rate': str(self.sr_combo.currentData()),
                'gain': str(self.gain_spin.value()),
                'detection_spin': str(self.detection_spin.value()),
                'threshold_spin': str(self.threshold_spin.value()),
                'fft_span': str(self.fft_span_spin.value()),
                'fft_center': str(self.fft_center_spin.value()),
                'px_max_threshold': str(self.px_max_threshold_spin.value()),
                'coeff_power_max': str(self.coeff_power_spin.value()),
                'audio_enabled': str(self.audio_checkbox.isChecked())
            }
            
            with open(config_path, "w", encoding="utf-8") as f:
                config.write(f)
                
            print(f"[INFO] CONFIG.INI saved successfully: {config_path.absolute()}")
        except Exception as e:
            print(f"[NOTE] CONFIG.INI save error: {e}")

    def upload_rmob_ftp(self, txt_path, jpg_path):
        if not getattr(self, 'ftp_enabled', False):
            return False

        bin_name = "ftp_uploader.exe" if os.name == 'nt' else "ftp_uploader"
        bin_path = self.base_dir / bin_name
        creation_flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0

        if bin_path.exists():
            cmd = [str(bin_path), str(self.base_dir), str(txt_path), str(jpg_path)]
        else:
            script_path = self.base_dir / "ftp_uploader.py"
            if not script_path.exists():
                print(f"[ERROR] FTP uploader binary not found: {bin_path}")
                return False
            cmd = [sys.executable, str(script_path), str(self.base_dir), str(txt_path), str(jpg_path)]

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30,
                creationflags=creation_flags
            )
            for line in result.stdout.splitlines():
                if line.strip():
                    print(line.strip())
            for line in result.stderr.splitlines():
                if line.strip():
                    print(f"[ERROR] {line.strip()}")
            return result.returncode == 0

        except Exception as e:
            print(f"[ERROR] Error during FTP transfer: {e}")
            return False

    def open_observer_dialog(self):
        from observer import ObserverDialog
        dialog = ObserverDialog(self)
        dialog.exec_()

    def on_detection_spin_changed(self, val):
        self.detection_level_line.setValue(val)

    def on_detection_line_moved(self):
        val = self.detection_level_line.value()
        self.detection_spin.blockSignals(True)
        self.detection_spin.setValue(val)
        self.detection_spin.blockSignals(False)

    def on_bp_changed(self):
        if self._updating_freqs:
            return
        self._updating_freqs = True

        f_min = self.freq_min_spin.value()
        f_max = self.freq_max_spin.value()
        center = (f_min + f_max) / 2.0

        bp_mhz = self.bp_spin.value() / 1000.0
        new_min = center - (bp_mhz / 2.0)
        new_max = center + (bp_mhz / 2.0)

        self.freq_min_spin.setValue(new_min)
        self.freq_max_spin.setValue(new_max)

        self._updating_freqs = False
        self.update_info_labels()

    def on_freq_changed(self):
        if self._updating_freqs:
            return
        self._updating_freqs = True

        f_min = self.freq_min_spin.value()
        f_max = self.freq_max_spin.value()

        if f_min >= f_max:
            f_min, f_max = f_max, f_min

        bp_mhz = abs(f_max - f_min)
        self.bp_spin.setValue(bp_mhz * 1000.0)

        self._updating_freqs = False
        self.update_info_labels()

    def update_info_labels(self):
        sample_rate = self.sr_combo.currentData()
        if sample_rate is None:
            sample_rate = 1024000

        resolution_hz = sample_rate / self.fft_size
        
        if resolution_hz < 1.0:
            self.res_display.setText(f"{resolution_hz * 1000.0:.2f} mHz")
        else:
            self.res_display.setText(f"{resolution_hz:.2f} Hz")

    def update_fft_y_range(self):
        span = self.fft_span_spin.value()
        center = self.fft_center_spin.value()
        
        ymin = center - (span / 2.0)
        ymax = center + (span / 2.0)
        self.fft_widget.setYRange(ymin, ymax, padding=0)
                
    def reset_levels(self):
        self.start_time = time.time()
        self.fixed_levels = None
        self.fwhm_history.clear()
        self.noise_history.clear()
        self.threshold_auto_set = False
        self.threshold_spin.setEnabled(False)
        self.threshold_spin.setValue(1)
        self.meteor_count = 0
        self.was_above_threshold = False
        self.lockout_end_time = 0.0
        self.last_reset_hour = datetime.now(timezone.utc).hour
        self.pending_waterfall_capture = False
        self.lines_since_detection = 0
        
        self.meteor_count_display.setText("0")
        self.fft_alert_curve.clear()

    def start_receiver(self):
        if self.is_running:
            return

        f_min = self.freq_min_spin.value()
        f_max = self.freq_max_spin.value()

        if f_min >= f_max:
            f_min, f_max = f_max, f_min
            self.freq_min_spin.setValue(f_min)
            self.freq_max_spin.setValue(f_max)

        center_freq_hz = int(((f_min + f_max) / 2.0) * 1_000_000)
        sample_rate = self.sr_combo.currentData()
        gain = self.gain_spin.value()

        self.fft_widget.setXRange(f_min, f_max)
        self.waterfall_widget.setXRange(f_min, f_max)

        self.is_running = True
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.recal_btn.setEnabled(True)
        self.freq_min_spin.setEnabled(False)
        self.freq_max_spin.setEnabled(False)
        self.bp_spin.setEnabled(False)
        self.sr_combo.setEnabled(False)
        self.res_display.setEnabled(False)
        self.gain_spin.setEnabled(False)
        self.reset_levels()
        
        current_dt = datetime.now(timezone.utc)
        hour = current_dt.hour
        day = current_dt.day
        month = current_dt.month
        year = current_dt.year
        self.observer_data = self.load_observer_ini()
        self.verify_or_create_initial_rmob(current_dt.year, current_dt.month)
        name = self.observer_data.get("NAME", "User")
        file_name = self.base_dir / f"{name}_{month:02d}{year}rmob.txt"
        rmob_path = Path(file_name)
        self.last_reset_hour = datetime.now(timezone.utc).hour
        self.matrix = self.load_or_create_rmob_matrix(rmob_path, year, month)
        
        cell_value = self.matrix.get((day, hour))
        self.meteor_count = cell_value if cell_value is not None else 0
        self.meteor_count_display.setText(str(self.meteor_count))      
        
        self.ftp_enabled = self.check_transfer_conditions()
        config_existing = self.load_parameters_from_ini()
        
        # --- RETRIEVING AUDIO STATE AND PASSING TO THE THREAD ---
        #audio_enabled = self.audio_checkbox.isChecked()

        self.thread = threading.Thread(
            target=self.processing_loop, 
            args=(center_freq_hz, sample_rate, gain), 
            daemon=True
        )
        self.thread.start()

    def check_transfer_conditions(self):
        observer_file_ok = False
        obs_path = self.base_dir / "OBSERVER.INI"
        if obs_path.exists():
            nom = self.observer_data.get("NAME", "User")
            E_mail = self.observer_data.get("E", "email")
            if len(nom) >= 3 and len(E_mail) >= 3:
                observer_file_ok = True                  

        now_dt = datetime.now(timezone.utc)
        nom_fichier = self.base_dir / f"{self.observer_data.get('NAME', 'User')}_{now_dt.month:02d}{now_dt.year}rmob.txt"
        rmob_exists = nom_fichier.exists()

        can_transfer = observer_file_ok and rmob_exists

        if not can_transfer:
            print("--- WARNING ---")
            if not observer_file_ok:
                print("-> OBSERVER.INI missing")
            if not rmob_exists:
                print(f"-> RMOB file ({nom_fichier.name}) unavailable.")
            print("FTP transfers disabled.")

        return can_transfer
        
    def open_help_doc(self):
        # Smart handling of the help PDF for PyInstaller or Script
        if getattr(sys, 'frozen', False):
            doc_base = Path(sys._MEIPASS)
        else:
            doc_base = self.base_dir

        doc_path = doc_base / "doc_sdr_colorgramme_v1.pdf"
        if doc_path.exists():
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(doc_path)))
        else:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(self, "Help Not Found", f"The documentation file could not be found:\n{doc_path.absolute()}")

    def stop_receiver(self):
        if not self.is_running:
            return
        self.is_running = False
        if self.process:
            try:
                self.process.terminate()
            except:
                pass
        current_dt = datetime.now(timezone.utc)
        self.verify_and_save_periodic_rmob(current_dt.year, current_dt.month, current_dt.day, current_dt.hour)
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.recal_btn.setEnabled(False)
        self.freq_min_spin.setEnabled(True)
        self.freq_max_spin.setEnabled(True)
        self.bp_spin.setEnabled(True)
        self.sr_combo.setEnabled(True)
        self.threshold_spin.setEnabled(False)

    def processing_loop(self, center_freq_hz, sample_rate, gain): 
        # Cross-platform handling to find rtl_sdr
        if os.name == 'nt':
            rtl_sdr_path = r"C:\Program Files\PothosSDR\bin\rtl_sdr.exe"
            creation_flags = subprocess.CREATE_NO_WINDOW
        else:
            rtl_sdr_path = "rtl_sdr"
            creation_flags = 0

        args = [rtl_sdr_path, "-f", str(center_freq_hz), "-s", str(sample_rate), "-g", str(gain), "-"] 
        
        fft_size = self.fft_size 
        chunk_size = fft_size * 2 
        
        # Constants and functions for audio defined once
        decimation_factor = int(sample_rate / AUDIO_RATE) 
        bfo_freq = 1000.0 
 
        def butter_lowpass(cutoff, fs, order=4): 
            nyq = 0.5 * fs 
            normal_cutoff = cutoff / nyq 
            b, a = butter(order, normal_cutoff, btype='low', analog=False) 
            return b, a 
 
        def butter_lowpass_filter(data, cutoff, fs, order=4): 
            b, a = butter_lowpass(cutoff, fs, order=order) 
            return lfilter(b, a, data) 

        self.audio_stream = None
        self.pyaudio_instance = None
        audio_was_enabled = False # Local variable to track the previous state

        # Outer reconnection loop (Watchdog)
        reconnect_attempts = 0
        max_reconnects = 5

        while self.is_running and reconnect_attempts < max_reconnects:
            try:
                print(f"[INFO] Starting rtl_sdr process (attempt {reconnect_attempts + 1})...")
                self.process = subprocess.Popen( 
                    args,  
                    stdout=subprocess.PIPE,  
                    stderr=subprocess.PIPE, 
                    creationflags=creation_flags 
                ) 
                
                reconnect_attempts = 0 

                while self.is_running:
                    # === DYNAMIC AUDIO MANAGEMENT (ON/OFF on the fly) ===
                    current_audio_enabled = self.is_audio_enabled
                    
                    if current_audio_enabled and not audio_was_enabled:
                        # The user just checked the box: start the stream
                        self.pyaudio_instance = pyaudio.PyAudio() 
                        try: 
                            self.audio_stream = self.pyaudio_instance.open(
                                format=pyaudio.paFloat32, channels=1, rate=AUDIO_RATE, 
                                output=True, frames_per_buffer=4096
                            )
                        except Exception as e:
                            print(f"[ERROR] PyAudio init failed: {e}")
                            self.audio_stream = None
                        audio_was_enabled = True

                    elif not current_audio_enabled and audio_was_enabled:
                        # The user just unchecked the box: close the stream cleanly
                        if self.audio_stream: 
                            try: 
                                self.audio_stream.stop_stream() 
                                self.audio_stream.close() 
                            except: pass
                            self.audio_stream = None
                        if self.pyaudio_instance: 
                            try: 
                                self.pyaudio_instance.terminate() 
                            except: pass
                            self.pyaudio_instance = None
                        audio_was_enabled = False
                    # ====================================================

                    raw_data = self.process.stdout.read(chunk_size) 
                    if not raw_data: 
                        print("[WARNING] rtl_sdr stream ended unexpectedly (EOF).")
                        break 
 
                    iq_uint8 = np.frombuffer(raw_data, dtype=np.uint8) 
                    if len(iq_uint8) < fft_size * 2: 
                        continue 
 
                    iq_float = (iq_uint8.astype(np.float32) - 127.5) / 127.5 
                    I = iq_float[0::2] 
                    Q = iq_float[1::2] 
                     
                    complex_signal = I + 1j * Q 
                    complex_signal = complex_signal - np.mean(complex_signal) 
 
                    fft_slice = complex_signal[:fft_size] * np.hanning(fft_size) 
                    fft_res = np.fft.fftshift(np.fft.fft(fft_slice)) 
                    fft_db = 20 * np.log10(np.abs(fft_res) + 1e-6) 
 
                    current_t = time.time() 
                    if current_t - self.last_waterfall_line_time >= self.line_interval: 
                        self.last_waterfall_line_time = current_t 
                        self.waterfall_data = np.roll(self.waterfall_data, shift=1, axis=0) 
                        self.waterfall_data[0, :] = fft_db 
 
                        if self.pending_waterfall_capture: 
                            self.lines_since_detection += 1 
                            if self.lines_since_detection >= self.target_lines_delay: 
                                self.pending_waterfall_capture = False 
                                QtCore.QMetaObject.invokeMethod(self, "trigger_waterfall_capture", QtCore.Qt.QueuedConnection) 
 
                    QtCore.QMetaObject.invokeMethod(self, "update_plots", QtCore.Qt.QueuedConnection, 
                                                    QtCore.Q_ARG(np.ndarray, fft_db), 
                                                    QtCore.Q_ARG(np.ndarray, self.waterfall_data), 
                                                    QtCore.Q_ARG(float, center_freq_hz), 
                                                    QtCore.Q_ARG(float, sample_rate)) 
 
                    # Audio processing only if the checkbox is checked AND the stream is open
                    if current_audio_enabled and self.audio_stream is not None:
                        n_samples = len(complex_signal) 
                        local_oscillator = np.exp(1j * 2.0 * np.pi * bfo_freq * np.arange(n_samples) / sample_rate) 
                        usb_mixed = complex_signal * local_oscillator 
                        audio_raw = np.real(usb_mixed)    
     
                        filtered_audio = butter_lowpass_filter(audio_raw, cutoff=3000.0, fs=sample_rate, order=4) 
                        audio_chunk = filtered_audio[::decimation_factor] 
                         
                        max_val = np.max(np.abs(audio_chunk)) 
                        if max_val > 1e-6: 
                            audio_chunk = audio_chunk / max_val * 0.8 
                        
                        try:
                            self.audio_stream.write(audio_chunk.astype(np.float32).tobytes(), exception_on_underflow=False)
                        except Exception:
                            pass

            except FileNotFoundError:
                print(f"[ERROR] Executable not found: {rtl_sdr_path}")
                self.is_running = False
                break
            except Exception as e:
                print(f"[ERROR] Exception in processing loop: {e}")
            
            if self.process:
                try:
                    self.process.terminate()
                    self.process.wait(timeout=1)
                except:
                    pass
            
            if self.is_running:
                reconnect_attempts += 1
                print(f"[INFO] Attempting to restart rtl_sdr in 3 seconds... ({reconnect_attempts}/{max_reconnects})")
                time.sleep(3.0)

        # Final cleanup when stopping the application completely
        if self.process:
            try:
                self.process.terminate()
            except:
                pass
                
        if self.audio_stream: 
            try: 
                self.audio_stream.stop_stream() 
                self.audio_stream.close() 
            except: pass 
        if self.pyaudio_instance: 
            try: 
                self.pyaudio_instance.terminate() 
            except: pass
                    
        self.is_running = False    
        
    def colorg(self, lec: int, lecmax: int) -> tuple:
        maxi = 4.0
        if lecmax != 0:
            colo = 4.0 * lec / lecmax
        else:
            colo = 0.0

        if lec == -1 or lec == "???" or lec == "?":
            r, g, b = 0, 0, 0
        elif 0 <= lec < lecmax / 3.0:
            r = 0
            g = round(255 * __import__("math").exp(-abs(colo - maxi / 3.0)))
            b = 255
        elif lecmax / 3.0 <= lec < 2.0 * lecmax / 3.0:
            g = 255
            r = round(255 * __import__("math").exp(-abs(colo - 2.0 * maxi / 3.0)))
            b = round(255 * __import__("math").exp(-abs(colo - maxi / 3.0)))
        elif 2.0 * lecmax / 3.0 <= lec < lecmax:
            r = 255
            g = round(255 * __import__("math").exp(-abs(colo - 2.0 * maxi / 3.0)))
            b = 0
        else:
            r = 255
            g = 0
            b = 0

        return (r, g, b)

    def search_max(self):
        colormax = 0
        if not hasattr(self, 'matrix') or not self.matrix:
            self.colormax = 1
            return 1
            
        for jo in range(1, 32):
            for he in range(24):
                val = self.matrix.get((jo, he))
                if val is not None and val != -1 and val != "???":
                    try:
                        ival = int(val)
                        if ival > colormax:
                            colormax = ival
                    except ValueError:
                        pass
                        
        if colormax < 1:
            colormax = 1
            
        self.colormax = colormax
        return self.colormax

    def draw_chart(self):
        img_width, img_height = 700, 220
        image = Image.new("RGB", (img_width, img_height), "white")
        draw = ImageDraw.Draw(image)
        
        font_path = "C:/Windows/Fonts/arial.ttf" if os.name == 'nt' else "arial.ttf"
        font_bold_path = "C:/Windows/Fonts/arialbd.ttf" if os.name == 'nt' else "arialbd.ttf"
        
        if not os.path.exists(font_path) and os.name != 'nt':
            font_path = "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"
            font_bold_path = "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"

        try:
            font = ImageFont.truetype(font_path, 11)
            font_bold = ImageFont.truetype(font_bold_path, 11)
        except IOError:
            font = ImageFont.load_default()
            font_bold = font

        observer_data = getattr(self, 'observer_data', {})
        
        fname_str = observer_data.get('FIRST NAME', '')
        name_str = observer_data.get('NAME', '')
        country_str = observer_data.get('COUNTRY', '')
        city_str = observer_data.get('CITY', '')
        antenna_str = observer_data.get('ANTENNA', '')
        azimut_str = observer_data.get('AZIMUT Deg', '0')
        elevation_str = observer_data.get('ELEVATION Deg', '90')
        preamplifier_str = observer_data.get('PRE-AMPLIFIER', '')
        receiver_str = observer_data.get('RECEIVER', '')
        observingmethod_str = observer_data.get('OBSERVING METHOD', '')
        remark_str = observer_data.get('REMARKS', '')
        frequencies_str = observer_data.get('FREQUENCY', '')
        
        lat_deg = observer_data.get('LATITUDE Deg', '00')
        lat_min = observer_data.get('LATITUDE MN', '00')
        lat_sec = observer_data.get('LATITUDE Sec', '00')
        sens_lat = observer_data.get('LATITUDE +/-', '+')
        
        long_deg = observer_data.get('LONGITUDE Deg', '000')
        long_min = observer_data.get('LONGITUDE MN', '00')
        long_sec = observer_data.get('LONGITUDE Sec', '00')
        sens_long = observer_data.get('LONGITUDE +/-', '-')

        temp_long = f"{long_deg.strip()}°{long_min.strip()}{long_sec.strip()}"
        if sens_long.strip() == '-':
            temp_long += " East"
        else:
            temp_long += " West"
            
        temp_lat = f"{lat_deg.strip()}°{lat_min.strip()}{lat_sec.strip()}"
        if sens_lat.strip() == '-':
            temp_lat += " South"
        else:
            temp_lat += " North"

        o1, o2 = 3, 60
        label_color = "black" 
                
        draw.text((o1, 0), "Observer   :", fill=label_color, font=font)
        draw.text((o1, 15), "Country   :", fill=label_color, font=font)
        draw.text((o1, 30), "City      :", fill=label_color, font=font)
        draw.text((o1 + 200, 0), "Location  :", fill=label_color, font=font)
        draw.text((o1 + 200, 30), "Frequency :", fill=label_color, font=font)
        draw.text((o1, 45), "Antenna   :", fill=label_color, font=font)
        draw.text((o1, 60), "RF preamp. :", fill=label_color, font=font)
        draw.text((o1 + 200, 60), "Receiver :", fill=label_color, font=font)
        draw.text((o1, 75), "Obs.Method :", fill=label_color, font=font)
        draw.text((o1, 90), "Computer  :", fill=label_color, font=font)

        draw.text((o2, 0), f"{fname_str} {name_str}", fill="black", font=font_bold)
        draw.text((o2, 15), country_str, fill="black", font=font_bold)
        draw.text((o2, 30), city_str, fill="black", font=font_bold)
        draw.text((o2 + 200, 0), temp_long, fill="black", font=font_bold)
        draw.text((o2 + 200, 15), temp_lat, fill="black", font=font_bold)
        draw.text((o2 + 200, 30), frequencies_str, fill="black", font=font_bold)
        draw.text((o2, 45), f"{antenna_str}        Az. : {azimut_str}°  El. : {elevation_str}°", fill="black", font=font_bold)
        draw.text((o2+8, 60), preamplifier_str, fill="black", font=font_bold)
        draw.text((o2 + 200, 60), receiver_str, fill="black", font=font_bold)
        draw.text((o2 + 10, 75), observingmethod_str, fill="black", font=font_bold)
        draw.text((o2+3, 90), remark_str, fill="black", font=font_bold)

        offset_img = 385
        colormax = getattr(self, 'colormax', 1)
        if colormax < 1:
            colormax = 1

        draw.text((22 + offset_img, 0), "1  Days --->", fill="black", font=font)
        draw.text((1 + offset_img, 13), "00h", fill="black", font=font)
        draw.text((1 + offset_img, 35), " UT", fill="black", font=font)
        draw.text((1 + offset_img, 60), "06h", fill="black", font=font)
        draw.text((1 + offset_img, 108), "12h", fill="black", font=font)
        draw.text((1 + offset_img, 155), "18h", fill="black", font=font)
        draw.text((1 + offset_img, 195), "23h", fill="black", font=font)
        draw.text((132 + offset_img, 0), "15", fill="black", font=font)
        draw.text((260 + offset_img, 0), "31", fill="black", font=font)
        
        draw.text((282 + offset_img, 195), "0   ", fill="black", font=font_bold)
        draw.text((282 + offset_img, 108), f"{round(colormax / 2)} ", fill="black", font=font_bold)
        draw.text((282 + offset_img, 13), f"{colormax}  ", fill="black", font=font_bold)

        draw.text((40 + offset_img, 209), " SDR Colorgramme v 1.0 - www.rmob.org", fill="red", font=font_bold)
        draw.rectangle([22 + offset_img, 15, 270 + offset_img, 207], fill="black")

        matrix = getattr(self, 'matrix', {})
        for j_t in range(1, 34):
            for i_t in range(24):
                if j_t < 32:
                    val = matrix.get((j_t, i_t))
                    if val is None or val == -1 or val == 0:
                        r, g, b = (0, 0, 0)
                    else:
                        r, g, b = self.colorg(val, colormax)
                    
                    x1 = 22 + offset_img + ((j_t - 1) * 8) + 1
                    y1 = 15 + (i_t * 8) + 1
                    x2 = x1 + 6
                    y2 = y1 + 6
                    draw.rectangle([x1, y1, x2, y2], fill=(r, g, b))
                
                elif j_t == 32:
                    sub_val = 23 - i_t
                    r, g, b = self.colorg(sub_val, 23)
                    
                    x1 = 22 + offset_img + (31 * 8) + 2 + 1
                    y1 = 15 + (i_t * 8) + 1
                    x2 = x1 + 6
                    y2 = y1 + 6
                    draw.rectangle([x1, y1, x2, y2], fill=(r, g, b))

        o2 = 120
        hist_x1, hist_y1 = o2, 110
        hist_x2, hist_y2 = 365, 205
        
        draw.rectangle([hist_x1, hist_y1, hist_x2, hist_y2], outline="black", fill="white")
        
        for i_t in range(26):
            gx = (o2 - 5) + (i_t * 10)
            if gx <= hist_x2:
                draw.line([(gx, hist_y2), (gx, hist_y2 + 2)], fill="black")

        now = datetime.now(timezone.utc)
        month, year = now.month, now.year
        active_day = 1
        _, nb_days = calendar.monthrange(year, month)
        for d in range(1, nb_days + 1):
            if any(matrix.get((d, h)) is not None for h in range(24)):
                active_day = d

        months_gb = ["", "January", "February", "March", "April", "May", "June", 
                     "July", "August", "September", "October", "November", "December"]
        month_str = months_gb[month] if month < len(months_gb) else "Month"

        draw.text((o2 + 80, 95), f" {month_str} {active_day} {year} ", fill="green", font=font_bold)
        draw.text((o1, 170), "Today hourly count", fill="navy", font=font_bold)
        
        draw.text((o2 - 12, hist_y2 - 8), "0,", fill="black", font=font_bold)
        labels_h = [("0h", 1), ("4h", 40), ("8h", 80), ("12h", 120), ("16h", 160), ("20h", 200), ("24h", 240)]
        for lbl, x_off in labels_h:
            if o2 + x_off < hist_x2:
                draw.text((o2 + x_off, hist_y2 + 2), lbl, fill="black", font=font)

        u = 0
        xmax = 0
        for i_t in range(24):
            val_h = matrix.get((active_day, i_t), 0)
            if val_h and val_h > u:
                u = val_h
                xmax = i_t
                
        if u <= 0:
            u = 1

        useful_height = 85.0
        scale = useful_height / float(u) if u > 0 else 1.0

        max_bar_height = round(u * scale)
        dash_y = hist_y2 - max_bar_height

        ppp = o2 - 2
        while ppp <= o2 + (xmax * 10):
            draw.line([(ppp, dash_y), (ppp + 3, dash_y)], fill="black")
            ppp += 6

        u_str = str(u)
        draw.text((o2 - len(u_str) * 8 - 4, dash_y - 5), u_str, fill="black", font=font_bold)

        for i in range(24):
            val_h = matrix.get((active_day, i))
            if val_h is not None and val_h > 0:
                bx1 = (i * 10) + o2 + 1
                bar_height = round(val_h * scale)
                by1 = hist_y2 - bar_height
                bx2 = bx1 + 8
                by2 = hist_y2
                if bx2 <= hist_x2:
                    draw.rectangle([bx1, by1, bx2, by2], fill="blue")

        observer_name_file = observer_data.get('NAME', 'Observer').strip().replace(' ', '_')
        jpgname = self.base_dir / f"{observer_name_file}_{month:02d}{year}.jpg"
        
        image.save(jpgname, "JPEG", dpi=(96, 96), quality=95)
        print(f"[INFO] Image successfully generated: {jpgname.name}")
        
        name = observer_data.get('NAME', 'User')
        nom_txt_rmob = f"{name}_{month:02d}{year}rmob.txt"
        
        self.upload_rmob_ftp(nom_txt_rmob, jpgname.name)

    def load_observer_ini(self):
        obs_data = {}
        self.observer_filename = self.base_dir / "OBSERVER.INI"
        if self.observer_filename.exists():
            try:
                with open(self.observer_filename, "r", encoding="utf-8") as f:
                    lines = f.readlines()
                    current_key = None
                    for line in lines:
                        line = line.strip()
                        if line.startswith("[") and line.endswith("]"):
                            current_key = line[1:-1].strip()
                        elif current_key and line:
                            obs_data[current_key] = line
            except Exception as e:
                print(f"[NOTE] OBSERVER.ini read error: {e}")
        else:
            print("[NOTE] OBSERVER.ini file not found, using default values.")
        return obs_data

    def generate_complete_rmob_lines(self, year, month, matrix):
        months_abbr = ["", "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
        month_abbr_3letters = months_abbr[month] if 1 <= month <= 12 else calendar.month_abbr[month].lower()
        _, nb_days = calendar.monthrange(year, month)
        
        final_lines = []
        hours_header = f"{month_abbr_3letters}|" + "  0h|  1h|  2h|  3h|  4h|  5h|  6h|  7h|  8h|  9h| 10h| 11h| 12h| 13h| 14h| 15h| 16h| 17h| 18h| 19h| 20h| 21h| 22h| 23h|"
        final_lines.append(hours_header + "\n")
        
        for j in range(1, nb_days + 1):
            line_str = f" {j:2d}|"
            for h in range(24):
                val = matrix.get((j, h))
                if val is None:
                    val_str = " ???"
                else:
                    val_str = f"{val:4d}"
                line_str += f"{val_str}|"
            final_lines.append(line_str + "\n")
            
        d = self.observer_data
        first_name = d.get("FIRST NAME", "Observer")
        name = d.get("NAME", "")
        country = d.get("COUNTRY", "France")
        city = d.get("CITY", "")
        
        lon_deg = d.get("LONGITUDE Deg", "000")
        lon_mn = d.get("LONGITUDE MN", "00")
        lon_sec = d.get("LONGITUDE Sec", "00")
        
        raw_lon_sign = d.get("LONGITUDE +/-", "-")
        lon_sign = "E" if raw_lon_sign == "-" else "W" if raw_lon_sign == "+" else raw_lon_sign
        
        lat_deg = d.get("LATITUDE Deg", "00")
        lat_mn = d.get("LATITUDE MN", "00")
        lat_sec = d.get("LATITUDE Sec", "00")
        
        raw_lat_sign = d.get("LATITUDE +/-", "+")
        lat_sign = "N" if raw_lat_sign == "+" else "S" if raw_lat_sign == "-" else raw_lat_sign
        
        lon_gmap = d.get("LONGITUDE GMAP", "0.0")
        lat_gmap = d.get("LATITUDE GMAP", "0.0")
        freq = d.get("FREQUENCY", "143.05 Mhz")
        antenna = d.get("ANTENNA", "HB9CV")
        azimut = d.get("AZIMUT Deg", "180")
        elevation = d.get("ELEVATION Deg", "90")
        preamp = d.get("PRE-AMPLIFIER", "no")
        receiver = d.get("RECEIVER", "SDR")
        remarks = d.get("REMARKS", "")
        e_key = d.get("E", "")
        
        final_lines.append(f"[Observer]{first_name} {name}\n")
        final_lines.append(f"[Country]{country}\n")
        final_lines.append(f"[City]{city}\n")
        final_lines.append(f"[Longitude]{lon_deg}°{lon_mn}{lon_sec} {lon_sign}\n")
        final_lines.append(f"[Latitude ]{lat_deg.zfill(3)}°{lat_mn}{lat_sec} {lat_sign}\n")
        final_lines.append(f"[Longitude GMAP]{lon_gmap}\n")
        final_lines.append(f"[Latitude GMAP]{lat_gmap}\n")
        final_lines.append(f"[Frequencies]{freq}\n")
        final_lines.append(f"[Antenna]{antenna}\n")
        final_lines.append(f"[Azimut Antenna]{azimut}\n")
        final_lines.append(f"[Elevation Antenna]{elevation}\n")
        final_lines.append(f"[Pre-Amplifier]{preamp}\n")
        final_lines.append(f"[Receiver]{receiver}\n")
        final_lines.append(f"[Observing Method] SDR Colorgramme v 1.0\n")
        final_lines.append(f"[Remarks]{remarks}\n")
        final_lines.append(f"[Soft FTP]SDR Colorgramme v 1.0\n")
        final_lines.append(f"[E]{e_key}\n")
        
        return final_lines

    def load_or_create_rmob_matrix(self, rmob_path, year, month):
        _, nb_days = calendar.monthrange(year, month)
        matrix = {(j, h): None for j in range(1, nb_days + 1) for h in range(24)}
        
        if rmob_path.exists():
            try:
                with open(rmob_path, "r", encoding="utf-8") as f:
                    lines = f.readlines()
                    for line in lines[1:]: 
                        line = line.strip()
                        if line.startswith("["): 
                            break
                        parts = line.split("|")
                        if len(parts) < 25: continue
                        try:
                            day = int(parts[0].strip())
                            for h in range(24):
                                val_str = parts[h+1].strip()
                                val = None if val_str == "???" else int(val_str)
                                matrix[(day, h)] = val
                        except ValueError: continue
            except Exception as e:
                print(f"[NOTE] RMOB read error: {e}")
        return matrix

    def verify_or_create_initial_rmob(self, year, month):
        name = self.observer_data.get("NAME", "User")
        rmob_path = self.base_dir / f"{name}_{month:02d}{year}rmob.txt"
        
        if not rmob_path.exists():
            print(f"[NOTE] RMOB file not found. Creating {rmob_path.name}...")
            _, nb_days = calendar.monthrange(year, month)
            empty_matrix = {(j, h): None for j in range(1, nb_days + 1) for h in range(24)}
            lines = self.generate_complete_rmob_lines(year, month, empty_matrix)
            try:
                with open(rmob_path, "w", encoding="utf-8") as f:
                    f.writelines(lines)
            except Exception as e:
                print(f"[NOTE] RMOB initial creation error: {e}")

    def verify_and_save_periodic_rmob(self, year, month, day, hour):
        name = self.observer_data.get("NAME", "User")
        rmob_path = self.base_dir / f"{name}_{month:02d}{year}rmob.txt"
        
        if not rmob_path.exists():
            _, nb_days = calendar.monthrange(year, month)
            empty_matrix = {(j, h): None for j in range(1, nb_days + 1) for h in range(24)}
            lines = self.generate_complete_rmob_lines(year, month, empty_matrix)
            try:
                with open(rmob_path, "w", encoding="utf-8") as f:
                    f.writelines(lines)
            except Exception as e:
                print(f"[NOTE] RMOB new month creation error: {e}")

        self.matrix = self.load_or_create_rmob_matrix(rmob_path, year, month)
        self.matrix[(day, hour)] = self.meteor_count
        self.meteor_count_display.setText(str(self.meteor_count))
            
        try:
            lines = self.generate_complete_rmob_lines(year, month, self.matrix)
            with open(rmob_path, "w", encoding="utf-8") as f:
                f.writelines(lines)
        except Exception as e:
            print(f"[NOTE] RMOB periodic write error: {e}")

    def closeEvent(self, event):
        sys.stdout = sys.__stdout__
        self.stop_receiver()
        if hasattr(self, 'sdr_process') and self.sdr_process:
            try:
                self.sdr_process.terminate()
                self.sdr_process.wait(timeout=2)
            except Exception:
                try:
                    self.sdr_process.kill()
                except Exception:
                    pass
            self.sdr_process = None
        event.accept()

    def log_message(self, message):
        print(message)
        current_dt = datetime.now(timezone.utc)
        year_folder = current_dt.strftime("%Y")
        month_folder = current_dt.strftime("%m")
    
        log_dir = self.base_dir / "Logs" / year_folder / month_folder
        os.makedirs(log_dir, exist_ok=True)
    
        filename = f"log_{current_dt.strftime('%Y-%m-%d')}.txt"
        filepath = log_dir / filename
    
        timestamp_str = current_dt.strftime("%Y-%m-%d %H:%M:%S")
        log_line = f"[{timestamp_str}] {message}\n"
    
        try:
            with open(filepath, "a", encoding="utf-8") as f:
                f.write(log_line)
        except Exception as e:
            print(f"[ERROR] unable to write log file : {e}")

    @QtCore.pyqtSlot()
    def trigger_waterfall_capture(self):
        current_dt = datetime.now(timezone.utc)
        year_folder = current_dt.strftime("%Y")
        month_folder = current_dt.strftime("%m")
        day_folder = current_dt.strftime("%d")
                    
        daily_capture_dir = self.waterfall_capture_dir / year_folder / month_folder / day_folder       
        os.makedirs(daily_capture_dir, exist_ok=True)
        
        if hasattr(self, 'last_detection_timestamp') and self.last_detection_timestamp:
            timestamp_str = self.last_detection_timestamp
        else:
            timestamp_str = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        
        jpg_filename = daily_capture_dir / f"waterfall_{timestamp_str}.jpg"
                
        fwhm_value = getattr(self, 'last_detection_fwhm', 0)
        px_max_value = getattr(self, 'last_detection_px_max', 0)
        
        text_item = None
        try:
            html_text = f'<div style="background-color: black; color: white; padding: 4px; font-weight: bold;">FWHM: {fwhm_value} px | px max: {px_max_value}</div>'
            text_item = pg.TextItem(html=html_text)

            view_box = self.waterfall_widget.getViewBox()
            x_range, y_range = view_box.viewRange()
            
            x_pos = x_range[0] + (x_range[1] - x_range[0]) * 0.03
            y_pos = y_range[1] - (y_range[1] - y_range[0]) * 0.08
            
            text_item.setPos(x_pos, y_pos)
            self.waterfall_widget.addItem(text_item)
            
            exporter = pyqtgraph.exporters.ImageExporter(self.waterfall_widget.plotItem)
            if 'quality' in exporter.parameters():
                exporter.parameters()['quality'] = 60
                
            exporter.export(str(jpg_filename))
            self.log_message(f"[INFO] Waterfall JPG saved with FWHM ({fwhm_value} px) & px_max ({px_max_value}): {jpg_filename.name}")
            
        except Exception as e:
            print(f"[NOTE] Waterfall JPG export error: {e}")
            
        finally:
            if text_item is not None:
                self.waterfall_widget.removeItem(text_item)

    @QtCore.pyqtSlot(np.ndarray, np.ndarray, float, float)
    def update_plots(self, fft_db, waterfall_matrix, center_freq_hz, sample_rate):
        f_min = (center_freq_hz - sample_rate / 2.0) / 1e6
        f_max = (center_freq_hz + sample_rate / 2.0) / 1e6
        frequencies = np.linspace(f_min, f_max, self.fft_size)

        current_noise = float(np.median(fft_db))      
        
        # The spinbox value represents the offset above the noise (e.g. 5.0 dB above)
        detection_offset = self.detection_spin.value()        
        
        # The detection threshold dynamically tracks the noise floor with a clean offset
        manual_detection_level = current_noise + detection_offset        
        current_threshold = self.threshold_spin.value()        
        
        # Safe retrieval of the coefficient (defaults to 1.5 if the widget does not exist yet)
        coeff_power_max = getattr(self, 'coeff_power_spin', None)
        coeff_val = coeff_power_max.value() if coeff_power_max else 1.5
        
        # The powerful echoes threshold uses the spinbox numerical value
        power_line_value = manual_detection_level + (detection_offset * coeff_val)
        
        max_peak = float(np.max(fft_db))        
        current_dt = datetime.now(timezone.utc)
        current_hour = current_dt.hour
        
        if current_hour != self.last_reset_hour:
            prev_dt = datetime.fromtimestamp(current_dt.timestamp() - 3600, tz=timezone.utc)
            self.verify_and_save_periodic_rmob(prev_dt.year, prev_dt.month, prev_dt.day, prev_dt.hour)
            self.search_max()
            self.draw_chart()
            self.meteor_count = 0
            self.meteor_count_display.setText("0")
            self.last_reset_hour = current_hour
            print(f"[INFO] Hourly counter reset (Hour: {current_hour:02d}:00:00)")

        max_fwhm_pixels = 0
        px_max = 0

        if not self.threshold_auto_set:
            max_peak = float(np.max(fft_db))
            half_max_value = (current_noise + max_peak) / 2.0
            
            above_cal = fft_db >= half_max_value
            if np.any(above_cal):
                changes = np.diff(above_cal.astype(int))
                starts = np.where(changes == 1)[0] + 1
                ends = np.where(changes == -1)[0] + 1
                if above_cal[0]:
                    starts = np.insert(starts, 0, 0)
                if above_cal[-1]:
                    ends = np.append(ends, len(above_cal))
                if len(starts) > 0 and len(ends) > 0:
                    for s, e in zip(starts, ends):
                        width = e - s
                        if width > max_fwhm_pixels:
                            max_fwhm_pixels = width
                    px_max = sum(e - s for s, e in zip(starts, ends))

            self.noise_history.append(current_noise)

            if len(self.fwhm_history) >= 200:
                initial_threshold = int(round(2.0 * float(np.mean(self.fwhm_history))))
                
                bad_calibration = False
                if initial_threshold <= 0:
                    initial_threshold = 2
                    bad_calibration = True

                initial_threshold = max(1, min(100, initial_threshold))
                self.threshold_spin.setValue(initial_threshold)
                self.threshold_spin.setEnabled(True)
                self.detection_spin.setValue(25.0)
                self.threshold_auto_set = True

                if bad_calibration:
                    from PyQt5.QtWidgets import QMessageBox
                    msg = QMessageBox(self)
                    msg.setIcon(QMessageBox.Warning)
                    msg.setWindowTitle("Calibration Warning")
                    msg.setText("Automatic calibration resulted in a zero or invalid FWHM threshold.")
                    msg.setInformativeText("It is recommended to restart the calibration, adjust the Detection Threshold, or check your radio hardware setup.")
                    msg.setStandardButtons(QMessageBox.Ok)
                    msg.exec_()

            detection_triggered = False
            alert_y = np.full_like(fft_db, np.nan)
        else:
            above = fft_db >= manual_detection_level
            detection_triggered = False
            alert_y = np.full_like(fft_db, np.nan)

            max_fwhm_pixels = 0
            px_max = 0

            if np.any(above):
                changes = np.diff(above.astype(int))
                starts = np.where(changes == 1)[0] + 1
                ends = np.where(changes == -1)[0] + 1
                
                if above[0]:
                    starts = np.insert(starts, 0, 0)
                if above[-1]:
                    ends = np.append(ends, len(above))
                    
                if len(starts) > 0 and len(ends) > 0:
                    for s, e in zip(starts, ends):
                        width = e - s
                        if width > max_fwhm_pixels:
                            max_fwhm_pixels = width
                    px_max = sum(e - s for s, e in zip(starts, ends))

            now_time = time.time()
            if now_time < getattr(self, 'lockout_end_time', 0):
                detection_triggered = False
            else:
                power_threshold_value = manual_detection_level * 2  
                is_powerful_narrow_echo = (max_peak >= power_threshold_value)
                
                if is_powerful_narrow_echo:
                    detection_triggered = True
                    self.last_detection_fwhm = max_fwhm_pixels
                    self.last_detection_px_max = px_max                                       
                    for s, e in zip(starts, ends):
                        if (e - s) == max_fwhm_pixels:
                            alert_y[s:e] = fft_db[s:e]
                            break                                        
                else:
                    if max_fwhm_pixels >= current_threshold:
                        if px_max < self.px_max_threshold_spin.value(): 
                            detection_triggered = True
                            self.last_detection_fwhm = max_fwhm_pixels
                            self.last_detection_px_max = px_max
                            for s, e in zip(starts, ends):
                                if (e - s) == max_fwhm_pixels:
                                    alert_y[s:e] = fft_db[s:e]
                                    break
                        else:
                            detection_triggered = False
                    else:
                        detection_triggered = False
                        
            self.fft_curve.setData(frequencies, fft_db)
            self.fft_alert_curve.setData(frequencies, alert_y)

        if not self.threshold_auto_set:
            self.fwhm_history.append(max_fwhm_pixels)
        else:
            # Optional: if you also want to feed it afterwards, or isolate it
            self.fwhm_history.append(max_fwhm_pixels)

        med_fwhm = float(np.median(self.fwhm_history)) if self.fwhm_history else 0.0
        self.fwhm_display.setText(f"{max_fwhm_pixels} px")
        self.med_fwhm_display.setText(f"{med_fwhm:.1f} px")
        self.px_max_display.setText(f"{px_max} px")

        self.fft_curve.setData(frequencies, fft_db)
        self.fft_alert_curve.setData(frequencies, alert_y)

        if self.threshold_auto_set:
            now = time.time()
            if detection_triggered:
                if now >= self.lockout_end_time:
                    current_dt = datetime.now(timezone.utc)
                    self.meteor_count += 1
                    self.meteor_count_display.setText(str(self.meteor_count))
                    self.lockout_end_time = now + 5.0
                    
                    year_folder = current_dt.strftime("%Y")
                    month_folder = current_dt.strftime("%m")
                    day_folder = current_dt.strftime("%d")                    
                    daily_capture_dir = self.capture_dir / year_folder / month_folder / day_folder
                    os.makedirs(daily_capture_dir, exist_ok=True)
                    
                    self.last_detection_timestamp = current_dt.strftime("%Y%m%d-%H%M%S")
                    filename = daily_capture_dir / f"capture_{self.last_detection_timestamp}.png"
                
                    self.fft_widget.plotItem.vb.lk() if hasattr(self.fft_widget.plotItem.vb, 'lk') else None
                
                    exporter = pyqtgraph.exporters.ImageExporter(self.fft_widget.plotItem)
                    exporter.parameters()['width'] = int(self.fft_widget.width())
                    exporter.parameters()['height'] = int(self.fft_widget.height())
                
                    exporter.export(str(filename))
                    if is_powerful_narrow_echo:
                        self.log_message(f"[INFO] RF spectrum saved (powerful narrow echo) {filename.name}")
                    else:
                        self.log_message(f"[INFO] RF spectrum saved: {filename.name}")                    
                    self.pending_waterfall_capture = True
                    self.lines_since_detection = 0

        current_minute = current_dt.minute
        ten_min_slice = (current_minute // 30) * 30

        if ten_min_slice != self.last_rmob_slice:
            self.last_rmob_slice = ten_min_slice
            self.verify_and_save_periodic_rmob(current_dt.year, current_dt.month, current_dt.day, current_dt.hour)
            self.search_max()
            self.draw_chart()

        self.median_line.setValue(current_noise)
        
        # Update the green line while blocking signals to avoid an infinite loop
        self.detection_level_line.blockSignals(True)
        self.detection_level_line.setValue(manual_detection_level)
        self.detection_level_line.blockSignals(False)
        
        self.powerful_threshold_line.setValue(power_line_value)
        
        current_time = time.time()
        if (current_time - self.start_time) < self.calibration_duration:
            min_level = current_noise - 2.0
            max_level = current_noise + 25.0
            self.fixed_levels = (min_level, max_level)
            self.waterfall_img.setImage(waterfall_matrix.T, autoLevels=False, levels=self.fixed_levels)
        else:
            if self.fixed_levels is not None:
                self.waterfall_img.setImage(waterfall_matrix.T, autoLevels=False, levels=self.fixed_levels)
            else:
                self.waterfall_img.setImage(waterfall_matrix.T, autoLevels=True)

        self.waterfall_img.setRect(QtCore.QRectF(f_min, 0, f_max - f_min, self.waterfall_history_size))
         
        
if __name__ == "__main__":
    app = QtWidgets.QApplication(sys.argv)
    window = SDRApp()
    window.show()
    sys.exit(app.exec_())