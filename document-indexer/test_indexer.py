from pathlib import Path
import sqlite3, subprocess, sys, tempfile, unittest
from docx import Document
from openpyxl import Workbook
from pptx import Presentation
from pptx.util import Inches
from reportlab.pdfgen.canvas import Canvas

class IndexerTest(unittest.TestCase):
 def test_build_and_index_sections(self):
    with tempfile.TemporaryDirectory() as d:
        base = Path(d)
        src = base / "sample"
        src.mkdir()
        pdf = Canvas(str(src/"demo.pdf"))
        pdf.drawString(72, 700, "P - 1 0 1 B")
        pdf.showPage()
        pdf.drawString(72, 700, "second page")
        pdf.showPage()
        pdf.showPage()
        pdf.save()
        word = Document(); word.add_paragraph("pump manual"); word.save(src/"demo.docx")
        wb = Workbook(); wb.active.title = "Inventory"; wb.active.append(["bearing", 12]); wb.save(src/"demo.xlsx")
        slides = Presentation(); slide = slides.slides.add_slide(slides.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1)).text="slide label"; slides.save(src/"demo.pptx")
        generated = src/"Generated"; generated.mkdir(); (generated/"skip.txt").write_text("skip")
        (src/"broken.pdf").write_bytes(b"not a pdf")
        db = base/"index.sqlite3"
        cmd = [sys.executable,str(Path(__file__).with_name("indexer.py")),str(src),str(db)]
        run = subprocess.run(cmd,capture_output=True,text=True)
        self.assertEqual(run.returncode,2,run.stderr)
        with sqlite3.connect(db) as con:
            self.assertEqual(con.execute("select count(*) from documents").fetchone()[0],5)
            self.assertEqual(con.execute("select location from sections where path='demo.pdf' order by section").fetchall(),[("page:1",),("page:2",),("page:3",)])
            self.assertEqual(con.execute("select count(*) from fulltext where fulltext match ?",('"P-101B"',)).fetchone()[0],1)
            self.assertEqual(con.execute("select location from sections where path='demo.xlsx'").fetchone()[0],"sheet:Inventory")
        (src/"broken.pdf").unlink()
        self.assertEqual(subprocess.run(cmd+["--replace"],capture_output=True).returncode,0)
        with sqlite3.connect(db) as con:
            self.assertEqual(con.execute("select count(*) from documents").fetchone()[0],4)

if __name__ == "__main__":
 unittest.main()
