"""Builds docs/Finance Paymob - Catalog Setup Guide.docx (how to fill courses in the Bitrix catalog)."""
from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor, Cm

OUT = Path(__file__).resolve().parent.parent / "docs" / "Finance Paymob - Catalog Setup Guide.docx"
BRAND = RGBColor(0x1F, 0x4E, 0x79)
GREY = RGBColor(0x55, 0x55, 0x55)

doc = Document()
for s in doc.sections:
    s.left_margin = s.right_margin = Cm(2.2)
    s.top_margin = s.bottom_margin = Cm(2)
base = doc.styles["Normal"]
base.font.name = "Calibri"
base.font.size = Pt(11)
for name, size in (("Heading 1", 17), ("Heading 2", 13)):
    st = doc.styles[name]
    st.font.name = "Calibri"
    st.font.size = Pt(size)
    st.font.bold = True
    st.font.color.rgb = BRAND


def shade(cell, hex_fill):
    pr = cell._tc.get_or_add_tcPr()
    el = OxmlElement("w:shd")
    el.set(qn("w:val"), "clear")
    el.set(qn("w:color"), "auto")
    el.set(qn("w:fill"), hex_fill)
    pr.append(el)


def para(text="", bold=False, italic=False, size=None, color=None, after=6):
    p = doc.add_paragraph()
    r = p.add_run(text)
    r.bold, r.italic = bold, italic
    if size:
        r.font.size = Pt(size)
    if color:
        r.font.color.rgb = color
    p.paragraph_format.space_after = Pt(after)
    return p


def rich(parts, style=None, after=4):
    """parts: list of (text, bold)."""
    p = doc.add_paragraph(style=style)
    for text, bold in parts:
        p.add_run(text).bold = bold
    p.paragraph_format.space_after = Pt(after)
    return p


def bullets(items):
    for it in items:
        if isinstance(it, tuple):
            rich([(it[0], True), (it[1], False)], style="List Bullet", after=2)
        else:
            doc.add_paragraph(it, style="List Bullet").paragraph_format.space_after = Pt(2)


def steps(items):
    """Numbered steps that restart at 1 in every list."""
    for n, it in enumerate(items, 1):
        p = doc.add_paragraph()
        p.paragraph_format.left_indent = Cm(0.9)
        p.paragraph_format.first_line_indent = Cm(-0.6)
        p.paragraph_format.space_after = Pt(3)
        p.add_run(f"{n}.  ")
        if isinstance(it, tuple):
            p.add_run(it[0]).bold = True
            p.add_run(it[1])
        else:
            p.add_run(it)


def table(header, rows, widths=None):
    t = doc.add_table(rows=1, cols=len(header))
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    for i, h in enumerate(header):
        c = t.rows[0].cells[i]
        c.text = ""
        r = c.paragraphs[0].add_run(h)
        r.bold = True
        r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
        shade(c, "1F4E79")
    for row in rows:
        cells = t.add_row().cells
        for i, val in enumerate(row):
            cells[i].text = ""
            cells[i].paragraphs[0].add_run(str(val))
    if widths:
        for row in t.rows:
            for i, w in enumerate(widths):
                row.cells[i].width = Cm(w)
    doc.add_paragraph().paragraph_format.space_after = Pt(2)
    return t


def note(title, text, fill="FFF4CE"):
    t = doc.add_table(rows=1, cols=1)
    t.style = "Table Grid"
    c = t.rows[0].cells[0]
    shade(c, fill)
    c.text = ""
    p = c.paragraphs[0]
    p.add_run(title + " ").bold = True
    p.add_run(text)
    doc.add_paragraph().paragraph_format.space_after = Pt(2)


# ── title ────────────────────────────────────────────────────────────────────
para("Finance Paymob", bold=True, size=13, color=GREY, after=0)
para("How to fill a course in the Bitrix catalog", bold=True, size=24, color=BRAND, after=2)
para("Packages, separate prices, labs, study materials and minimum prices", size=12, color=GREY, after=10)
para(
    "Every sale on the Admissions tab starts from a product in the Bitrix catalog. If the product is filled "
    "correctly, the agent picks the course, picks the package, sees the right price, and the system checks "
    "that price against the minimum. This guide shows how to fill the catalog so that all of this works.",
    after=8,
)
para("Who reads this: the people who add and edit products in the catalog (CRM, Products).", italic=True, color=GREY)

# ── 1 ────────────────────────────────────────────────────────────────────────
doc.add_heading("1. The idea in one minute", 1)
bullets([
    ("A course is one product. ", "Example: Unity 3D (product 12898)."),
    ("A course sold in packages has variations. ", "Each package (Standard, Premium, Self-Paced) is its own "
     "variation under the course, with its own price and its own minimum price."),
    ("A lab or a study material is its own product. ", "It has its own price and is linked to the course it "
     "belongs to. One lab can belong to many courses."),
    ("Every product that can be sold needs two prices: ", "the normal selling price and the minimum price. "
     "The minimum is the lowest amount an agent may sell for without a manager approving it."),
])
note("Important:", "Today the portal has only one price type (BASE). There is no minimum price anywhere yet. "
     "Until the minimum price type is created (Section 2) and filled, the system treats every sale as "
     "'minimum price missing' and asks a manager to approve it.")

# ── 2 ────────────────────────────────────────────────────────────────────────
doc.add_heading("2. One-time setup by the Bitrix administrator", 1)
doc.add_heading("2.1 Create the Minimum price type", 2)
steps([
    "Open CRM, then Products (the catalog). Open the catalog settings with the gear icon.",
    "Open Price types (the menu name can differ slightly; if you cannot find it, ask your Bitrix administrator).",
    ("Add a new price type. ", "Name it exactly: Minimum price. If there is a code (XML ID) field, write MIN_PRICE."),
    "Do not make it the base price. BASE stays the normal selling price.",
    "Save. Now every product page has a second price line called Minimum price.",
])
para("The system looks for a price type called MIN_PRICE, Minimum, Min price, Minimum price or Min. price. "
     "Any of these names works. Use one of them exactly.", color=GREY)

doc.add_heading("2.2 Check the list options once", 2)
table(
    ["Field", "Options today", "What to fix"],
    [
        ["Course Package (course page)", "Self-Paced, Premium, Standard", "Fine."],
        ["Course Package (variation)", "Premium, standard, Self-pased", "Fix the spelling to Self-Paced and use a capital S in Standard, so both lists match."],
        ["Lab (variation)", "yes, Know", "'Know' looks like a typo for 'No'. Fix it."],
        ["Product Type", "Course, Lab, Study Material", "Add 'Exam' only if you want exams offered with a course. Tell the app team afterwards."],
    ],
    widths=[4.2, 5.3, 7.0],
)

# ── 3 ────────────────────────────────────────────────────────────────────────
doc.add_heading("3. Filling a course (the fields on the product page)", 1)
para("Open the product, for example the Unity 3D page. These are the blocks you see and what to put in them.")
table(
    ["Block / field", "What to enter", "Used by the system?"],
    [
        ["Name", "The course name exactly as agents search it, for example 'Unity 3D'. No package words in the name.", "Yes. Agents search by name."],
        ["Active", "Yes. A product or variation that is not active is not offered.", "Yes."],
        ["Product Type", "Course", "Yes. Separates courses from labs and materials."],
        ["Course Package (on the course)", "The main package, for example Premium. Optional when the course has variations.", "Information only."],
        ["Hawkeye", "Hawkeye or Non Hawkeye.", "Yes. New cross-sell leads copy it."],
        ["Hours, Duration, Certificate", "As on the course outline, for example 35 hours, 5 days - 8 hours a day, Certificate.", "Information."],
        ["Training Mode", "Hybrid, Online or Classroom. Fill it once only (the page now shows the field twice).", "Information."],
        ["Price", "The selling price in AED, with VAT included. Leave 0 when the price is on the variations.", "Yes (see Section 4)."],
        ["Minimum price", "The lowest price an agent may sell for, with VAT included.", "Yes (see Section 5)."],
    ],
    widths=[4.2, 8.3, 4.0],
)
note("VAT:", "Write prices and minimum prices the way the customer pays them, with VAT included. The Admissions "
     "tab compares the amount typed by the agent (VAT included) with the minimum price.", fill="E8F1FA")

# ── 4 ────────────────────────────────────────────────────────────────────────
doc.add_heading("4. A course with packages and separate prices", 1)
para("Use this when the same course is sold as Standard, Premium or Self-Paced at different prices.")
doc.add_heading("4.1 How to create it", 2)
steps([
    "Create the course product (Section 3). Choose the product type that allows variations (a product with variations).",
    "Open the Variations block of the course and add one variation for each package.",
    ("On each variation, fill: ", "Course Package (Standard, Premium or Self-Paced), Type (Per PAX or Batch), "
     "Lab (yes or no, if that applies), Active = Yes."),
    ("On each variation, set both prices: ", "Price (BASE) and Minimum price. Each package has its own pair."),
    "Save the course and open it again to check that every variation shows its package and both prices.",
])
doc.add_heading("4.2 Example: Unity 3D", 2)
table(
    ["Variation", "Course Package", "Price (BASE)", "Minimum price"],
    [
        ["Unity 3D", "Standard", "for example 3,500 AED", "for example 3,000 AED"],
        ["Unity 3D", "Premium", "for example 5,500 AED", "for example 5,000 AED"],
        ["Unity 3D", "Self-Paced", "for example 4,500 AED", "for example 4,000 AED"],
    ],
    widths=[3.5, 4.0, 4.5, 4.5],
)
para("The amounts above are examples only. Use your real prices.", italic=True, color=GREY)
note("Check this one:", "On the Unity 3D page the Standard variation is priced 400 AED while Premium and "
     "Self-Paced are 5,500 AED. If 400 is a test value, correct it before selling.")
doc.add_heading("4.3 What the agent sees", 2)
steps([
    "On the Admissions tab the agent clicks + Add course and picks the course (Unity 3D).",
    "The system asks: Choose the package for Unity 3D. It lists Standard, Premium and Self-Paced, each with its price.",
    "The agent picks one. The course is added as 'Unity 3D - Premium' with the Premium price in the amount box.",
    "The agent can change the amount if the customer gets a discount.",
])
note("Good to know:", "A course with only one variation (or none) is added straight away, with no question. "
     "Only courses with two or more packages ask which one.", fill="E8F1FA")

# ── 5 ────────────────────────────────────────────────────────────────────────
doc.add_heading("5. How the minimum price works when selling", 1)
table(
    ["Situation", "What happens"],
    [
        ["Amount typed is the same or higher than the minimum", "The payment link can go out without approval."],
        ["Amount typed is lower than the minimum", "The sale is held. The department manager gets an approval request and can approve or change the price."],
        ["The product has no minimum price", "The sale is held for manager approval, with the message 'Inventory/catalog minimum price is missing'."],
        ["The course is not linked to the catalog at all", "The sale is held for manager approval."],
    ],
    widths=[7.0, 9.5],
)
bullets([
    "The check uses the exact product that is sold. For a course with packages that is the variation, "
    "so the minimum must be filled on every variation.",
    "For a course without packages, fill the minimum on the course itself.",
    "Agents do not need to know the minimum. They type the amount. The system does the comparison.",
])

# ── 6 ────────────────────────────────────────────────────────────────────────
doc.add_heading("6. Labs and study materials linked to a course", 1)
para("A lab or study material is a separate product. When it is linked to a course, the Admissions tab "
     "offers it under that course with its price.")
doc.add_heading("6.1 How to create and link one", 2)
steps([
    "Create a new product. Name it clearly, for example 'Unity 3D Lab'.",
    ("Product Type: ", "Lab or Study Material."),
    ("Associated course: ", "click + Add and choose the course (or courses) it belongs to. This is the link."),
    ("Prices: ", "set the Price (BASE) and the Minimum price, with VAT included."),
    "Active = Yes. Save.",
])
note("Either side works:", "You can also open the course and add the lab in the course's own Associated "
     "course field. The system reads the link from both sides. One lab can be linked to many courses.",
     fill="E8F1FA")
doc.add_heading("6.2 What the agent sees", 2)
bullets([
    "After adding a course, a box appears under it: Also available with this course.",
    "It lists the linked labs and study materials, each marked Lab or Study material, with the price.",
    "The agent clicks + Add and the item joins the order at that price. Remove puts it back in the list.",
    "A course with nothing linked shows no box.",
    "After you change links in Bitrix, it can take up to 10 minutes to show on the Admissions tab.",
])

# ── 7 ────────────────────────────────────────────────────────────────────────
doc.add_heading("7. Checklist before a product is ready to sell", 1)
table(
    ["Check", "Course (no packages)", "Course with packages", "Lab / Study material"],
    [
        ["Name is clear, Active = Yes", "Yes", "Yes (course and each variation)", "Yes"],
        ["Product Type is set", "Course", "Course", "Lab or Study Material"],
        ["Variations added with Course Package", "-", "Yes, one per package", "-"],
        ["Price (BASE) filled, VAT included", "On the course", "On every variation", "On the product"],
        ["Minimum price filled, VAT included", "On the course", "On every variation", "On the product"],
        ["Associated course linked", "-", "-", "Yes"],
        ["Hawkeye set", "Yes", "Yes", "-"],
    ],
    widths=[5.3, 3.6, 4.2, 3.6],
)

# ── 8 ────────────────────────────────────────────────────────────────────────
doc.add_heading("8. Tidy-up list from the catalog today", 1)
para("These were found by checking the catalog. They are small, and fixing them avoids confusion.")
bullets([
    ("Product Type and Associated course are empty on all 1,428 products. ", "Labs and materials will only appear "
     "under a course after you fill them, as in Section 6. Start with the courses you sell most."),
    ("No minimum price type exists. ", "Create it (Section 2) and fill it on every product that is sold."),
    ("Spelling in the lists: ", "'Self-pased' and 'Know' (Section 2.2)."),
    ("Unity 3D page: ", "Training Mode appears twice, there is a 'New section' with a 'test' field, and the Standard "
     "variation price looks like a test value."),
])

para("")
para("Questions about this guide: ask the Finance Paymob team.", italic=True, color=GREY)
OUT.parent.mkdir(parents=True, exist_ok=True)
doc.save(OUT)
print("saved", OUT)
