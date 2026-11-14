import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import zipfile, re
from rtl_export import *

def test_direction():
    assert detect_direction("منطق اللغة") == "rtl"
    assert detect_direction("(1) Some Aspects of X") == "ltr"
    assert detect_direction("(1) لسان العرب") == "rtl"      # digits/parens are not strong
    assert detect_direction("١٣٦") is None                  # bare page number
    assert detect_direction("١٣٦", fallback="rtl") == "rtl"

def test_tidy():
    assert tidy_arabic_punctuation("مؤنثة ثم تطورت ، وأصبحت .") == "مؤنثة ثم تطورت، وأصبحت."
    assert tidy_arabic_punctuation("A. J Wernick , x") == "A. J Wernick , x"   # Latin untouched
    assert tidy_arabic_punctuation("| شمس | مؤنث |") == "| شمس | مؤنث |"        # table untouched

def test_runs():
    """RTL paragraph = every run flagged rtl, no Arabic/Latin splitting."""
    import xml.dom.minidom
    from rtl_export import build_document_xml
    doc = build_document_xml("فقد نادى دريت Wright ، وغيره من\n\n(1) Some Aspects of Wernick\n")
    paras = re.findall(r"<w:p>.*?</w:p>", doc, re.S)
    ar, en = paras[0], paras[1]
    assert ar.count("<w:r>") == 1 and ar.count("<w:rtl/>") == 1
    assert "فقد نادى دريت Wright ، وغيره من" in ar          # text untouched, in one run
    assert "<w:rtl/>" not in en and "<w:bidi/>" not in en

def test_docx(tmp="/tmp/t.docx"):
    md = open(os.path.join(os.path.dirname(__file__), "sample.md"), encoding="utf-8").read()
    export_docx(md, tmp)
    z = zipfile.ZipFile(tmp)
    assert z.testzip() is None
    doc = z.read("word/document.xml").decode("utf-8")
    import xml.dom.minidom; xml.dom.minidom.parseString(doc)    # well-formed
    paras = re.findall(r"<w:p>.*?</w:p>", doc, re.S)
    ltr_footnote = [p for p in paras if "Some Aspects" in p][0]
    assert "<w:bidi/>" not in ltr_footnote                       # English footnote stays LTR
    arabic = [p for p in paras if "ويؤيد" in p][0]
    assert "<w:bidi/>" in arabic and "<w:rtl/>" in arabic
    page_no = [p for p in paras if "١٣٦" in p][0]
    assert "<w:bidi/>" in page_no                                # neutral follows surrounding flow
    assert "<w:bidiVisual/>" in doc                              # table columns run right-to-left
    assert 'w:type="page"' in doc                                # --- became a page break
    assert "szCs" in doc                                         # complex-script size present

def test_html_and_md():
    md = open(os.path.join(os.path.dirname(__file__), "sample.md"), encoding="utf-8").read()
    h = markdown_to_html(md)
    assert 'dir="rtl"' in h and 'dir="ltr"' in h
    assert '<div dir="rtl">' in prepare_markdown(md, "html")
    assert RLM in prepare_markdown(md, "rlm")
    assert prepare_markdown(md, "none") == md


def test_strip_ui():
    raw = "--- OCR Result (Images Batch 1/2) ---\nنص عربي\n\n" + "-"*40 + "\n\n--- OCR Result (Images Batch 2/2) ---\nمرحبا\n\n" + "-"*40 + "\n"
    out = strip_ui_decorations(raw)
    assert "OCR Result" not in out and "-"*40 not in out
    assert "نص عربي" in out and "مرحبا" in out

def test_control_chars_and_empty_table():
    from rtl_export import _x, _table_xml, DocxOptions
    assert _x("قبل\x0cبعد\x01.") == "قبل" + "بعد" + "."
    assert "&" not in _x("a&b") or "&amp;" in _x("a&b")
    assert _table_xml([], "rtl", DocxOptions()) == ""       # nothing usable -> caller skips it
    assert _table_xml([[]], "rtl", DocxOptions()) == ""     # only empty rows -> same
    assert _table_xml([["a", "b"]], "rtl", DocxOptions())   # one real row -> doesn't raise

def test_invalid_xml_chars_and_fences():
    import xml.dom.minidom
    from rtl_export import build_document_xml, prepare_markdown
    for ch in ("\ufffe", "\uffff", "\ud800"):
        doc = build_document_xml("نص " + ch + " نص")
        xml.dom.minidom.parseString(doc.encode("utf-8"))      # must be well-formed
    md = "```\nline one\n\nمرحبا\n```\n\nنص عربي\n"
    out = prepare_markdown(md, "html")
    fence = out.split("```")[1]
    assert "<div" not in fence and "مرحبا" in fence             # code untouched
    assert '<div dir="rtl">' in out                             # normal paragraph still wrapped

if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f(); print("PASS", n)
