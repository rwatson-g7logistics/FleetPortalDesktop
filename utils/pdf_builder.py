"""
utils/pdf_builder.py
--------------------
Generates unified single-source PDF service reports by combining form data,
tire/brake telemetry, compressed photos (HEIC/PNG/JPG), and attached vendor PDFs.
"""

import os
import tempfile
from pathlib import Path
from PIL import Image
import pillow_heif
from pypdf import PdfWriter
from PySide6.QtGui import QTextDocument, QPdfWriter, QPageSize
from PySide6.QtCore import QMarginsF

# Enable HEIC support for Apple iPhone photos
pillow_heif.register_heif_opener()


def create_service_report_pdf(service_data: dict, file_paths: list, output_filepath: str) -> str:
    """
    Compiles the HTML service report, converts attached images (HEIC/PNG/JPG),
    and appends all pages from attached PDFs into one unified PDF file.
    """
    Path(output_filepath).parent.mkdir(parents=True, exist_ok=True)

    # Extract core & telemetry metrics safely
    tire_count = int(service_data.get('tire_count', 0) or 0)
    tire_positions = str(service_data.get('tire_positions', 'N/A') or 'N/A')
    location = str(service_data.get('location', 'Commercial Shop') or 'Commercial Shop')
    cost_type = str(service_data.get('payment_route', 'Provider') or 'Provider')

    tread_df = int(service_data.get('tread_df', 0) or 0)
    tread_pf = int(service_data.get('tread_pf', 0) or 0)
    tread_dr = int(service_data.get('tread_dr', 0) or 0)
    tread_pr = int(service_data.get('tread_pr', 0) or 0)

    brk_f_mm = int(service_data.get('brake_front_mm', 0) or 0)
    brk_f_pct = int(service_data.get('brake_front_pct', 0) or 0)
    brk_r_mm = int(service_data.get('brake_rear_mm', 0) or 0)
    brk_r_pct = int(service_data.get('brake_rear_pct', 0) or 0)
    rotors = str(service_data.get('rotor_condition', '') or '')

    # Build optional Tire & Component Telemetry section
    telemetry_html = ""
    has_tread = any(d > 0 for d in (tread_df, tread_pf, tread_dr, tread_pr))
    has_brakes = (brk_f_mm > 0 or brk_r_mm > 0)

    if tire_count > 0 or tire_positions != "N/A" or has_tread or has_brakes:
        telemetry_html += """
        <div class="section">
            <h2>Component &amp; Tire Telemetry</h2>
            <table class="meta-table">
        """
        if tire_count > 0 or tire_positions != "N/A":
            telemetry_html += f"""
                <tr>
                    <td><span class="label">Tires Replaced (Qty):</span> {tire_count}</td>
                    <td><span class="label">Wheel Positions:</span> {tire_positions}</td>
                </tr>
            """
        if has_tread:
            telemetry_html += f"""
                <tr>
                    <td colspan="2">
                        <span class="label">Tread Depths (32nds):</span>
                        DF: {tread_df}/32" &nbsp;|&nbsp; PF: {tread_pf}/32" &nbsp;|&nbsp;
                        DR: {tread_dr}/32" &nbsp;|&nbsp; PR: {tread_pr}/32"
                    </td>
                </tr>
            """
        if has_brakes:
            telemetry_html += f"""
                <tr>
                    <td><span class="label">Front Brakes:</span> {brk_f_mm} mm ({brk_f_pct}%)</td>
                    <td><span class="label">Rear Brakes:</span> {brk_r_mm} mm ({brk_r_pct}%) &nbsp;|&nbsp; <span class="label">Rotors:</span> {rotors or 'Good'}</td>
                </tr>
            """
        telemetry_html += "</table></div>"

    # 1. Build the HTML Document Template
    html_content = f"""
    <html>
    <head>
        <style>
            body {{ font-family: Helvetica, Arial, sans-serif; font-size: 11pt; color: #000; }}
            h1 {{ color: #2C3E50; border-bottom: 2px solid #34495E; padding-bottom: 6px; font-size: 16pt; }}
            h2 {{ color: #2C3E50; border-bottom: 1px solid #BDC3C7; padding-bottom: 4px; font-size: 13pt; margin-top: 18px; }}
            .section {{ margin-bottom: 16px; }}
            .label {{ font-weight: bold; color: #34495E; }}
            .meta-table {{ width: 100%; border-collapse: collapse; margin-top: 6px; }}
            .meta-table td {{ padding: 6px 8px; border: 1px solid #D5D8DC; vertical-align: top; }}
            .notes-box {{ background-color: #F8F9F9; border: 1px solid #D5D8DC; padding: 10px; }}
        </style>
    </head>
    <body>
        <h1>Service &amp; Incident Report — Unit {service_data.get('vehicle_id', 'Unknown')}</h1>
        
        <div class="section">
            <table class="meta-table">
                <tr>
                    <td><span class="label">Date:</span> {service_data.get('date', '')}</td>
                    <td><span class="label">Service Mileage:</span> {int(service_data.get('mileage', 0) or 0):,} mi</td>
                </tr>
                <tr>
                    <td><span class="label">Vendor / Tech:</span> {service_data.get('vendor', '')}</td>
                    <td><span class="label">Location:</span> {location}</td>
                </tr>
                <tr>
                    <td><span class="label">Invoice #:</span> {service_data.get('invoice_num', '')}</td>
                    <td><span class="label">Cost Type:</span> {cost_type} (${float(service_data.get('cost', 0.0) or 0.0):,.2f})</td>
                </tr>
                <tr>
                    <td colspan="2"><span class="label">Service Types:</span> {service_data.get('service_type', '')}</td>
                </tr>
            </table>
        </div>

        {telemetry_html}
        
        <div class="section">
            <h2>Reported Issue &amp; Repair Performed</h2>
            <div class="notes-box">{str(service_data.get('notes', '')).replace(chr(10), '<br>')}</div>
        </div>
    """

    temp_files = []
    attached_pdfs = []

    if file_paths:
        image_blocks = []
        for path in file_paths:
            if not path or not os.path.exists(path):
                continue
            ext = Path(path).suffix.lower().lstrip('.')

            if ext == 'pdf':
                attached_pdfs.append(path)
                continue

            # 2. Process and Compress Images (HEIC/PNG/JPG)
            try:
                img = Image.open(path)
                img = img.convert("RGB")
                img.thumbnail((800, 1200), Image.Resampling.LANCZOS)

                temp_fd, temp_path = tempfile.mkstemp(suffix='.jpg')
                os.close(temp_fd)
                temp_files.append(temp_path)

                img.save(temp_path, "JPEG", quality=80)
                img_uri = Path(temp_path).as_uri()
                image_blocks.append(
                    f'<div style="text-align: center; margin-top: 16px;">'
                    f'<p><b>Attachment:</b> {os.path.basename(path)}</p>'
                    f'<img src="{img_uri}" width="550" /></div><br><hr>'
                )
            except Exception as e:
                image_blocks.append(
                    f"<p><i>[Failed to load image: {os.path.basename(path)} - Error: {str(e)}]</i></p>"
                )

        if image_blocks:
            html_content += "<h2>Attached Photo Documentation</h2>" + "".join(image_blocks)

        if attached_pdfs:
            pdf_names = ", ".join(os.path.basename(p) for p in attached_pdfs)
            html_content += f"<p><i>Appended PDF Document(s) follow on subsequent pages: {pdf_names}</i></p>"

    html_content += "</body></html>"

    # 3. Print HTML to a temporary base PDF, then merge any attached PDFs
    base_fd, temp_base_pdf = tempfile.mkstemp(suffix='.pdf')
    os.close(base_fd)
    temp_files.append(temp_base_pdf)

    try:
        doc = QTextDocument()
        doc.setHtml(html_content)

        writer = QPdfWriter(temp_base_pdf)
        writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
        writer.setPageMargins(QMarginsF(15, 15, 15, 15))
        doc.print_(writer)

        merger = PdfWriter()
        merger.append(temp_base_pdf)

        for pdf_path in attached_pdfs:
            try:
                merger.append(pdf_path)
            except Exception as e:
                print(f"[PDF MERGE WARNING] Could not append '{os.path.basename(pdf_path)}': {e}")

        with open(output_filepath, "wb") as out_f:
            merger.write(out_f)
        merger.close()

    finally:
        # 4. Clean up all temporary local images and intermediate PDF
        for temp_file in temp_files:
            try:
                os.remove(temp_file)
            except OSError:
                pass

    return output_filepath