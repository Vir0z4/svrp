from PyQt6.QtWidgets import QDialog, QLabel, QLineEdit, QPushButton, QFileDialog, QMessageBox
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QIcon

from launcher import native_path, run_batch_elevated

class ManualMod(QDialog):
    def __init__(self, main_window):
        super().__init__()
        self.main_window = main_window
        self.setFixedSize(475, 265)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, False)

        self.setWindowTitle("Sony VAIO Recovery Patcher (.mod)")
        self.setWindowIcon(QIcon("VAIO.ico"))

        self.heading_text = QLabel("Sony VAIO Recovery Patcher (SVRP)", self)
        self.heading_text.setGeometry(12, 10, 500, 30)
        self.heading_text.setStyleSheet("font: 16pt")
        self.heading_text.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        
        self.heading_text = QLabel("GUI v2.0.2", self)
        self.heading_text.setGeometry(367, 0, 500, 30)
        self.heading_text.setStyleSheet("font: 8pt")
        
        self.warning_label = QLabel("Please use the automatic patcher for faster, bulk file extraction.", self)
        self.warning_label.setGeometry(12, 42, 500, 35)
        self.warning_label.setStyleSheet("font: 8pt; font-weight:bold;")

        self.input_bar = QLineEdit(self)
        self.input_bar.setGeometry(12, 105, 340, 20)

        self.input_bar_label = QLabel("Input folder with .mod file:", self)
        self.input_bar_label.setGeometry(12, 80, 200, 20)

        self.open_file_button = QPushButton("Open folder", self)
        self.open_file_button.setGeometry(365, 100, 100, 30)
        self.open_file_button.clicked.connect(self.open_file)
        
        self.output_bar = QLineEdit(self)
        self.output_bar.setGeometry(12, 155, 340, 20)

        self.output_bar_label = QLabel("Output folder:", self)
        self.output_bar_label.setGeometry(12, 130, 200, 20)
        
        self.open_file_button_2 = QPushButton("Open folder", self)
        self.open_file_button_2.setGeometry(365, 150, 100, 30)
        self.open_file_button_2.clicked.connect(self.open_file_2)
        
        self.file_bar = QLineEdit(self)
        self.file_bar.setGeometry(12, 210, 150, 20)

        self.file_bar_label = QLabel("Enter name of .mod file (with extension) you desire to extract:", self)
        self.file_bar_label.setGeometry(12, 182, 350, 20)
        
        self.file_bar_label_2 = QLabel("(example: 'MODJ-164418.mod')", self)
        self.file_bar_label_2.setGeometry(170, 197, 250, 45)

        self.patch_button = QPushButton("Extract", self)
        self.patch_button.setGeometry(365, 225, 100, 30)
        self.patch_button.clicked.connect(self.patch)
        
        self.back_button = QPushButton("Back", self)
        self.back_button.setGeometry(420, 5, 50, 20)
        self.back_button.clicked.connect(self.back)

        self.bottom_text = QLabel("© 2024 Vir0z4 Network IT", self)
        self.bottom_text.setGeometry(5, 230, 200, 30)
        self.bottom_text.setStyleSheet("font: 7pt")
        self.bottom_text.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom)

    def open_file(self):
        options = QFileDialog.Option.ReadOnly
        folder_name = QFileDialog.getExistingDirectory(self, "Select folder", options=options)
        if folder_name:
            self.input_bar.setText(folder_name)
            
    def open_file_2(self):
        options = QFileDialog.Option.ReadOnly
        folder_name = QFileDialog.getExistingDirectory(self, "Select folder", options=options)
        if folder_name:
            self.output_bar.setText(folder_name)
            
    def back(self):
        self.close()
        self.main_window.show()

    def patch(self):
        input_path = self.input_bar.text().strip()
        output_path = self.output_bar.text().strip()
        file_name = self.file_bar.text().strip()

        if not input_path or not output_path or not file_name:
            QMessageBox.warning(self, 'Error', "You have not filled one or more of the input bars!")
        else:
            run_batch_elevated(r"C:\SVRP\modpatcher.bat",
                               native_path(input_path), native_path(output_path), file_name)