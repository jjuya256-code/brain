from email.message import EmailMessage
from pathlib import Path
import tempfile, sqlite3, unittest, shutil
from PIL import Image, ImageDraw, ImageFont
from reportlab.pdfgen.canvas import Canvas
from indexer import build

class FakeE5:
    model_id = "test-only"
    dims = 384
    def embed_passages(self, chunks):
        return [[1.0] + [0.0]*383 for _ in chunks]

class Extended(unittest.TestCase):
    def test_mail_and_vectors(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder); src=root/"src"; src.mkdir()
            msg=EmailMessage(); msg["Subject"]="sample mail"; msg["From"]="test@example.org"
            msg.set_content("bearing report")
            msg.add_attachment(b"ATTACHMENT_SECRET",maintype="application",subtype="octet-stream",filename="inspection.dat")
            (src/"example.eml").write_bytes(msg.as_bytes())
            out=root/"index.sqlite3"
            counts=build(src,out,embedder=FakeE5())
            self.assertGreater(counts["vectors"],0)
            with sqlite3.connect(out) as db:
                body,=db.execute("select text from sections").fetchone()
                self.assertIn("bearing report",body)
                self.assertIn("inspection.dat",body)
                self.assertNotIn("ATTACHMENT_SECRET",body)
                self.assertEqual(db.execute("select distinct length(embedding) from embeddings").fetchall(),[(1536,)])
                self.assertEqual(db.execute("pragma foreign_key_check").fetchall(),[])
    @unittest.skipUnless(shutil.which("tesseract"),"Tesseract is not installed")
    def test_real_ocr_image_and_scanned_pdf(self):
        from local_ocr import TesseractEngine
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder); src=root/"src"; src.mkdir()
            img=Image.new("RGB",(1000,260),"white")
            ImageDraw.Draw(img).text((45,70),"PUMP 123",fill="black",font=ImageFont.truetype("DejaVuSans.ttf",72))
            img.save(src/"label.png")
            pdf=Canvas(str(src/"scan.pdf"))
            pdf.drawImage(str(src/"label.png"),40,500,500,130)
            pdf.showPage(); pdf.save()
            out=root/"ocr.sqlite3"
            counts=build(src,out,ocr=TesseractEngine())
            self.assertEqual(counts["needs_ocr"],0)
            with sqlite3.connect(out) as db:
                self.assertEqual(db.execute("select count(*) from fulltext where fulltext match 'PUMP'").fetchone()[0],2)
