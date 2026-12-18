"""Build the Finance Paymob guide for sales agents (PDF, plain language, no screenshots)."""

from __future__ import annotations

from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    KeepTogether,
    PageBreak,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "Finance Paymob - Sales Agent Guide.pdf"

NAVY = colors.HexColor("#1F3A5F")
TEAL = colors.HexColor("#1B8A8F")
INK = colors.HexColor("#243044")
MUTED = colors.HexColor("#5B6B80")
LINE = colors.HexColor("#D5DEE8")
SOFT = colors.HexColor("#F3F6F9")
AMBER_BG, AMBER = colors.HexColor("#FFF4D6"), colors.HexColor("#B7791F")
GREEN_BG, GREEN = colors.HexColor("#E6F4EA"), colors.HexColor("#2F855A")
RED_BG, RED = colors.HexColor("#FDE8E8"), colors.HexColor("#C0392B")
BLUE_BG = colors.HexColor("#E8F1FB")

W, H = A4
MARGIN = 18 * mm
CONTENT_W = W - 2 * MARGIN

base = ParagraphStyle("base", fontName="Helvetica", fontSize=10.2, leading=14.6, textColor=INK, alignment=TA_LEFT)
S = {
    "body": base,
    "small": ParagraphStyle("small", parent=base, fontSize=9, leading=12.4, textColor=MUTED),
    "h1": ParagraphStyle("h1", parent=base, fontName="Helvetica-Bold", fontSize=16, leading=20, textColor=NAVY,
                         spaceBefore=14, spaceAfter=6),
    "h2": ParagraphStyle("h2", parent=base, fontName="Helvetica-Bold", fontSize=11.6, leading=15, textColor=TEAL,
                         spaceBefore=9, spaceAfter=3),
    "bullet": ParagraphStyle("bullet", parent=base, leftIndent=13, bulletIndent=2, spaceAfter=2.2),
    "cell": ParagraphStyle("cell", parent=base, fontSize=9.4, leading=12.6),
    "cellb": ParagraphStyle("cellb", parent=base, fontSize=9.4, leading=12.6, fontName="Helvetica-Bold"),
    "head": ParagraphStyle("head", parent=base, fontSize=9.2, leading=12, fontName="Helvetica-Bold", textColor=colors.white),
    "title": ParagraphStyle("title", parent=base, fontName="Helvetica-Bold", fontSize=27, leading=31, textColor=colors.white),
    "subtitle": ParagraphStyle("subtitle", parent=base, fontSize=12.5, leading=17, textColor=colors.HexColor("#D8E6F3")),
    "tag": ParagraphStyle("tag", parent=base, fontName="Helvetica-Bold", fontSize=8, leading=10, textColor=colors.white,
                          alignment=1),
    "num": ParagraphStyle("num", parent=base, fontName="Helvetica-Bold", fontSize=13, leading=16, textColor=NAVY,
                          alignment=1),
}


def P(text: str, style: str = "body") -> Paragraph:
    return Paragraph(text, S[style])


def bullets(items: list[str]) -> list[Paragraph]:
    return [Paragraph(t, S["bullet"], bulletText="•") for t in items]


def callout(kind: str, title: str, text: str) -> Table:
    bg, bar = {"tip": (GREEN_BG, GREEN), "warn": (AMBER_BG, AMBER), "stop": (RED_BG, RED), "info": (BLUE_BG, NAVY)}[kind]
    cell = [Paragraph(f"<b>{title}</b>", ParagraphStyle("ct", parent=S["body"], textColor=bar, fontSize=10, leading=13)),
            Spacer(1, 2), Paragraph(text, S["cell"])]
    t = Table([[cell]], colWidths=[CONTENT_W])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), bg),
        ("LINEBEFORE", (0, 0), (0, -1), 3.2, bar),
        ("LEFTPADDING", (0, 0), (-1, -1), 10), ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    return t


def table(rows: list[list], widths: list[float], header: bool = True, zebra: bool = True) -> Table:
    data = []
    for r_index, row in enumerate(rows):
        out = []
        for c_index, value in enumerate(row):
            if isinstance(value, str):
                style = "head" if header and r_index == 0 else ("cellb" if c_index == 0 else "cell")
                out.append(Paragraph(value, S[style]))
            else:
                out.append(value)
        data.append(out)
    t = Table(data, colWidths=[w * CONTENT_W for w in widths], repeatRows=1 if header else 0)
    style = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7), ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LINEBELOW", (0, 0), (-1, -1), 0.5, LINE),
        ("BOX", (0, 0), (-1, -1), 0.6, LINE),
    ]
    if header:
        style += [("BACKGROUND", (0, 0), (-1, 0), NAVY)]
    if zebra:
        for i in range(1 if header else 0, len(rows)):
            if (i % 2) == 0:
                style.append(("BACKGROUND", (0, i), (-1, i), SOFT))
    t.setStyle(TableStyle(style))
    return t


def tag(label: str, color) -> Table:
    t = Table([[Paragraph(label, S["tag"])]], colWidths=[22 * mm], rowHeights=[6 * mm])
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), color), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                           ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
    return t


def journey() -> Table:
    steps = [
        ("1", "You", TEAL, "Check the customer details on the lead",
         "Name, email and phone. The payment link and the invoice go to this email."),
        ("2", "You", TEAL, "Fill the Admissions tab by hand",
         "Add the courses the customer bought, the amount for each, and the course details."),
        ("3", "You", TEAL, "Set the payment plan on the lead",
         "Pay in full, or in installments with an amount, a date and a payment method for each."),
        ("4", "You", TEAL, "Move the lead to Generate Payment Link",
         "The system checks the price and the plan, then emails the customer."),
        ("5", "Manager", AMBER, "Approves, only when needed",
         "A low price or an unusual plan needs a manager's approval first."),
        ("6", "Customer", NAVY, "Opens the link, accepts the terms and pays",
         "By card, Tabby or Tamara, by bank transfer, or in cash at the office."),
        ("7", "Automatic", MUTED, "Invoice, receipt and cards",
         "The invoice is attached, and the Sales, Finance and course cards are created."),
        ("8", "Automatic", MUTED, "Next installments are sent on time",
         "The customer gets the next link a day before it is due, until everything is paid."),
    ]
    rows = [[P(f"<b>{n}</b>", "num"), tag(who.upper(), col),
             [Paragraph(f"<b>{title}</b>", S["cell"]), Paragraph(text, S["small"])]]
            for n, who, col, title, text in steps]
    t = Table(rows, colWidths=[10 * mm, 25 * mm, CONTENT_W - 35 * mm])
    t.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LINEBELOW", (0, 0), (-1, -2), 0.5, LINE),
        ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ("BOX", (0, 0), (-1, -1), 0.6, LINE),
        ("BACKGROUND", (0, 0), (-1, -1), colors.white),
    ]))
    return t


def cover() -> list:
    band = Table(
        [[[Paragraph("Finance Payment Guide", S["title"]), Spacer(1, 3),
           Paragraph("for Sales Agents", S["title"]), Spacer(1, 8),
           Paragraph("From the Admissions tab to the last installment. What you do, and what the system does for you.",
                     S["subtitle"])]]],
        colWidths=[CONTENT_W])
    band.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), NAVY),
        ("LEFTPADDING", (0, 0), (-1, -1), 16), ("RIGHTPADDING", (0, 0), (-1, -1), 16),
        ("TOPPADDING", (0, 0), (-1, -1), 20), ("BOTTOMPADDING", (0, 0), (-1, -1), 20),
    ]))
    return [band, Spacer(1, 5), P("Learners Point &nbsp;·&nbsp; Internal use &nbsp;·&nbsp; December 2026", "small"),
            Spacer(1, 10)]


def build() -> None:
    story: list = cover()

    story += [P("How this guide works", "h1"),
              P("You do <b>four things</b> on the lead: check the customer, fill the Admissions tab, set the payment plan, "
                "and ask for the payment link. Everything after that happens by itself. "
                "In this guide, <b>YOU</b> means something you do, and <b>AUTOMATIC</b> means the system does it."),
              Spacer(1, 6), journey()]

    # 1 ---------------------------------------------------------------------------------
    story += [P("1. Check the customer details", "h1"),
              *bullets([
                  "<b>Name</b> is spelled correctly.",
                  "<b>Email</b> is real and typed correctly. The payment link, the receipt and the invoice are all sent to it.",
                  "<b>Phone</b> has the country code, for example +971.",
              ]),
              Spacer(1, 4),
              callout("warn", "A wrong email is the most common problem",
                      "If the email is wrong the customer never gets the link, and nothing on the lead will tell you why. "
                      "Read it back to the customer before you continue.")]

    # 2 ---------------------------------------------------------------------------------
    story += [P("2. Fill the Admissions tab (by hand)", "h1"),
              P("Open the lead and click the tab called <b>Admissions</b>. The form does not open by itself, so you always open "
                "it yourself. <b>Fill it before you ask for the payment link.</b> Without it the link is not sent."),
              Spacer(1, 3),
              callout("info", "Two different things on a lead",
                      "<b>Products</b> on the lead = the courses the customer <i>asked about</i>. Leave them as they are. "
                      "<b>Admissions tab</b> = the courses the customer <i>really bought</i>, and the price of each. "
                      "The payment, the invoice and the cards are all built from the Admissions tab."),
              P("Step 2.1 &nbsp;Add the courses the customer bought", "h2"),
              *bullets([
                  "Click <b>+ Add course</b>.",
                  "Type at least 2 letters of the course name, for example <i>CHRM</i>, and pick the course from the list.",
                  "Repeat for every course the customer is buying. A course can only be added once.",
              ]),
              P("Step 2.2 &nbsp;Type the amount for each course", "h2"),
              *bullets([
                  "Type what the customer pays for that course, <b>VAT included</b>.",
                  "Choose the tax for that course: <b>VAT 5%</b> or <b>No tax</b>.",
                  "The total on the lead (Total Amount) is updated for you. Do not type it yourself.",
              ]),
              P("Step 2.3 &nbsp;Fill the details of each course", "h2"),
              P("Every course has its own box. Fill all the fields marked with a red star. "
                "These are the same details you used to fill when closing the deal.")]

    fields = [
        ["Field", "What to enter", "Must fill?"],
        ["Training start date", "Pick the date from the calendar.", "Yes"],
        ["Mode of training", "Offline, Online or Hybrid.", "Yes"],
        ["Course package", "Self Paced, Standard or Premium Package.", "Optional"],
        ["Batch type", "Public Batch or Private Batch.", "Yes"],
        ["Course duration", "For example <i>24 Hours</i>.", "Yes"],
        ["Class timing", "For example <i>10:00 AM - 02:00 PM</i>.", "Yes"],
        ["Date of enrollment", "Pick the date from the calendar.", "Yes"],
        ["Is the schedule finalized?", "Yes or No.", "Yes"],
        ["Is a trainer profile shared?", "Yes or No.", "Yes"],
        ["Certificates promised", "For example <i>LP &amp; KHDA</i>.", "Yes"],
        ["Training cost (AED)", "The training cost as agreed.", "Yes"],
        ["Exam voucher cost (AED)", "Only if there is an exam voucher.", "Optional"],
        ["Exam kit / study material cost (AED)", "Only if there is a kit or material.", "Optional"],
    ]
    story += [Spacer(1, 3), table(fields, [0.34, 0.50, 0.16])]

    story += [P("Step 2.4 &nbsp;Click Save details", "h2"),
              *bullets([
                  "Each course shows a green <b>Complete</b> label when all its needed fields are filled.",
                  "If a course shows <b>3 missing</b> (or any number), open it and fill the empty fields.",
                  "Click <b>Save details</b> at the bottom. Unsaved work is lost if you close the tab.",
              ]),
              Spacer(1, 4),
              callout("warn", "When can you change things?",
                      "You can add or remove a course, or change a price, <b>only before the first payment</b>. "
                      "The course details (dates, timing and so on) can be edited at any time, even after the customer has paid.")]

    # 3 ---------------------------------------------------------------------------------
    story += [P("3. Set the payment plan on the lead", "h1"),
              P("On the lead, the payment fields tell the system how the customer will pay.")]

    plan = KeepTogether([
        P("Paying everything at once", "h2"),
        *bullets(["Choose <b>Payment 1 Mode</b> (how they will pay).",
                  "Leave the other installment fields empty. The link will ask for the full amount."]),
        P("Paying in installments", "h2"),
        *bullets([
            "Choose the <b>Number Of Instalments</b>.",
            "For each installment fill the <b>amount</b>, the <b>date</b> (the due date for installment 2, 3 and 4) and the "
            "<b>Payment Mode</b>.",
            "The installments must <b>add up to the total amount</b>. Check the sum before you save.",
        ]),
        Spacer(1, 3),
        table([
            ["Installment", "Amount", "Due date", "Payment mode"],
            ["1 (first payment)", "AED 2,000", "Today", "Card"],
            ["2", "AED 2,000", "1 Feb 2027", "Cash"],
        ], [0.28, 0.2, 0.2, 0.32]),
        P("Example for a course with a total of AED 4,000.", "small"),
    ])
    story += [plan, Spacer(1, 4),
              P("What each payment mode means for the customer", "h2"),
              table([
                  ["Payment mode", "What the customer gets"],
                  ["Card / Website payment", "A link to an online page, then the card payment."],
                  ["Tabby", "A link to an online page, then Tabby (pay in parts with Tabby)."],
                  ["Tamara", "A link to an online page, then Tamara."],
                  ["Bank transfer", "Bank details, and a page to upload the transfer receipt. Finance checks it."],
                  ["Cash", "A message to pay at the office. There is no online link."],
              ], [0.3, 0.7]),
              Spacer(1, 4),
              callout("warn", "Each installment has its own mode",
                      "Installment 2 does <b>not</b> copy installment 1. If installment 1 is Card and installment 2 should also be "
                      "Card, set <b>Payment 2 Mode</b> yourself, before the due date.")]

    # 4 ---------------------------------------------------------------------------------
    story += [P("4. Ask for the payment link", "h1"),
              *bullets([
                  "Save the lead.",
                  "Move the lead to the stage <b>Generate Payment Link</b>.",
                  "Look at the <b>timeline</b> of the lead. It shows that the link was sent, or that it is waiting for a "
                  "manager, or a message that tells you what is missing.",
              ]),
              Spacer(1, 4),
              callout("stop", "Message: \"No course added yet\"",
                      "This means the Admissions tab has no course. Open the Admissions tab, add the courses with their amounts, "
                      "click <b>Save details</b>, then move the lead to Generate Payment Link again "
                      "(if it is already there, move it back one stage and forward again)."),
              P("When a manager must approve first", "h2"),
              P("The link waits for a manager's approval when:"),
              *bullets([
                  "a course price is <b>below the lowest allowed price</b>,",
                  "a course is <b>not in the normal course list</b>, or",
                  "the plan is unusual: a very small first payment, too many installments, or due dates very far apart.",
              ]),
              P("The manager gets an email, checks the amount and the courses, and chooses Approve or Reject with a note. "
                "After approval the customer gets the link by itself. If it is rejected, fix the price, the course or the "
                "plan as the note says, save, and ask for the link again.")]

    # 5 ---------------------------------------------------------------------------------
    story += [P("5. What the customer sees", "h1"),
              table([
                  ["Step", "What happens"],
                  ["1. Email", "The customer gets an email with a payment link."],
                  ["2. Details", "The customer says if the course is for themselves or for someone else, and gives the "
                                 "student name if it is someone else."],
                  ["3. Check", "They see the course, the amount to pay now and the balance after paying."],
                  ["4. Terms", "They read and accept the Terms and refund policy."],
                  ["5. Pay", "They pay with the mode you set: card, Tabby, Tamara, bank transfer or cash at the office."],
                  ["6. Done", "They see a thank-you page and receive the receipt and the invoice by email."],
              ], [0.2, 0.8]),
              Spacer(1, 3),
              P("The name on the invoice is the name the customer confirms on the first payment page. "
                "If the course is for someone else, the student name they type is used.", "small")]

    # 6 ---------------------------------------------------------------------------------
    story += [P("6. After the customer pays (all automatic)", "h1"),
              P("You do not need to do anything for these steps. Check them on the lead if the customer asks."),
              *bullets([
                  "<b>Payment recorded.</b> The amount paid and the balance update on the lead.",
                  "<b>Invoice.</b> A PDF invoice is attached and emailed with the receipt. A later installment is added to the "
                  "same invoice. It does not make a second invoice.",
                  "<b>Stage.</b> The lead moves to <b>Payment Received</b>.",
                  "<b>Course details check.</b> The lead moves on to <b>Deal Won</b> only when every course on the Admissions tab "
                  "shows <b>Complete</b>. If one is missing, you are told. Open the Admissions tab, fill it and click "
                  "<b>Save details</b>. The lead then moves on by itself.",
                  "<b>Cards.</b> A Sales deal and one <b>Finance</b> deal are created for the order. Each course also gets its own "
                  "Course Operations card with the details you filled in.",
                  "<b>Courses and payments tab.</b> On the deal, this tab shows every course with its share of the money, "
                  "what has been paid, what is left, and the installment plan.",
              ]),
              P("When the customer bought more than one course", "h2"),
              *bullets([
                  "If the course they first asked about was bought too, it stays on this lead. "
                  "<b>Every other course they bought gets its own new lead.</b> The new lead is marked Hawkeye or Non Hawkeye "
                  "automatically, based on its own course.",
                  "If the course they first asked about was <b>not</b> bought, every bought course gets a new lead, and the "
                  "first lead is moved to <b>Deal Lost</b> with a note. This is normal. It is not a mistake.",
                  "The money paid is divided between the courses by price. A course with a higher price gets a bigger share.",
              ])]

    # 7 ---------------------------------------------------------------------------------
    story += [P("7. Later installments (automatic)", "h1"),
              table([
                  ["When", "What the system does"],
                  ["1 day before the due date", "The customer is emailed the next payment (link, cash message or bank details, "
                                                "depending on that installment's mode)."],
                  ["2 days after the due date", "If it is still unpaid, the customer gets <b>one</b> reminder email."],
                  ["Every day", "The system also checks every day for any email that was missed, and sends it."],
                  ["When half is paid", "The Finance card moves to <b>50% payment done</b>."],
                  ["When everything is paid", "The Finance card moves to <b>Complete payment</b> and the status shows Fully paid."],
              ], [0.3, 0.7]),
              Spacer(1, 4),
              callout("tip", "What you can do to help",
                      "Before each due date, check that the <b>payment mode</b> for that installment is right. "
                      "If the customer is marked as lost, no more emails are sent.")]

    # 8 ---------------------------------------------------------------------------------
    story += [P("8. Cash and bank transfer", "h1"),
              P("Cash", "h2"),
              *bullets(["The customer is told to pay at the office and brings the reference from the email.",
                        "A <b>Cash Desk</b> colleague finds the customer in the queue, collects the exact amount, "
                        "records it and uploads a photo as proof.",
                        "The payment counts when the Cash Desk confirms it. Do not mark it as paid yourself."]),
              P("Bank transfer", "h2"),
              *bullets(["The customer pays at their bank, then uploads the receipt on the payment page.",
                        "<b>Finance</b> checks the receipt and approves it or rejects it with a reason.",
                        "The payment counts only <b>after Finance approves</b>."])]

    # 9 ---------------------------------------------------------------------------------
    story += [P("9. Checklist before you ask for the link", "h1")]
    check = [
        "Customer name, email and phone are correct.",
        "Every course the customer bought is added in the <b>Admissions tab</b>, with the amount and the tax.",
        "Each course shows <b>Complete</b>, and I clicked <b>Save details</b>.",
        "The total on the lead matches what I agreed with the customer.",
        "A payment mode is chosen for <b>every</b> installment.",
        "The installments add up to the total, and the due dates are filled.",
    ]
    rows = [[P("[&nbsp;&nbsp;&nbsp;]", "cell"), P(t, "cell")] for t in check]
    ct = Table(rows, colWidths=[12 * mm, CONTENT_W - 12 * mm])
    ct.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, -1), 0.5, LINE),
                            ("BOX", (0, 0), (-1, -1), 0.6, LINE), ("BACKGROUND", (0, 0), (-1, -1), SOFT),
                            ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    story += [ct]

    # 10 --------------------------------------------------------------------------------
    story += [P("10. Common problems", "h1"),
              table([
                  ["What you see", "What to do"],
                  ["The customer did not get the link.", "Check the email on the lead. Then look at the timeline. If it is waiting "
                                                         "for a manager, ask the manager to approve."],
                  ["Message: \"No course added yet\".", "Add the courses in the Admissions tab, save, and ask for the link again."],
                  ["The link has the wrong amount.", "Fix the courses or the installments on the lead <b>before</b> the first payment, "
                                                     "save, and ask for a new link. A changed price may need approval again."],
                  ["The customer paid but the lead still looks unpaid.", "Wait a few minutes and refresh. If it is still wrong, "
                                                                         "write down the lead number and the time and tell support."],
                  ["The lead stays at Payment Received.", "A course is missing its details. Open the Admissions tab, fill the course "
                                                          "that shows missing, and click <b>Save details</b>."],
                  ["Installment 2 says cash, but the customer wants to pay by card.", "Change <b>Payment 2 Mode</b> on the lead, then "
                                                                                     "ask support to send the link again."],
                  ["There is no online link for installment 2.", "Check that Payment 2 Mode is not Cash, and that the due date is filled."],
              ], [0.38, 0.62])]

    # 11 --------------------------------------------------------------------------------
    do = ["Fill the <b>Admissions tab</b> for every sale, before the link.",
          "Check the email address with the customer.",
          "Set a payment mode for every installment.",
          "Use the <b>latest</b> email link if a new one was sent.",
          "Fill missing course details quickly, so the deal can move on."]
    dont = ["Do not mark a payment as paid because the customer says so.",
            "Do not type the total yourself. It comes from the Admissions tab.",
            "Do not change the Products to show what was bought. Use the Admissions tab.",
            "Do not assume installment 2 uses the same mode as installment 1.",
            "Do not send an old link when a new one was issued."]
    both = Table([[
        [P("<b>Do</b>", "cellb"), Spacer(1, 3)] + [Paragraph(t, S["bullet"], bulletText="✓") for t in do],
        [P("<b>Do not</b>", "cellb"), Spacer(1, 3)] + [Paragraph(t, S["bullet"], bulletText="×") for t in dont],
    ]], colWidths=[CONTENT_W / 2, CONTENT_W / 2])
    both.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"),
                              ("BACKGROUND", (0, 0), (0, 0), GREEN_BG), ("BACKGROUND", (1, 0), (1, 0), RED_BG),
                              ("LEFTPADDING", (0, 0), (-1, -1), 10), ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                              ("TOPPADDING", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
    story += [P("11. Do and do not", "h1"), both]

    # 12 --------------------------------------------------------------------------------
    story += [P("12. When you need help", "h1"),
              P("Send these details to support. Never send passwords."),
              *bullets(["The <b>lead number</b> (and the Finance deal number, if there is one).",
                        "The <b>customer email</b>.",
                        "Which installment it is about: 1, 2, 3 or 4.",
                        "What you expected, what happened, and a screenshot of the <b>timeline</b>."])]

    doc = BaseDocTemplate(str(OUT), pagesize=A4, leftMargin=MARGIN, rightMargin=MARGIN, topMargin=16 * mm, bottomMargin=18 * mm,
                          title="Finance Payment Guide for Sales Agents", author="Learners Point")

    def footer(canvas, document) -> None:
        canvas.saveState()
        canvas.setStrokeColor(LINE)
        canvas.line(MARGIN, 13 * mm, W - MARGIN, 13 * mm)
        canvas.setFont("Helvetica", 8.2)
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN, 8.5 * mm, "Finance Payment Guide for Sales Agents  |  Learners Point  |  Internal use")
        canvas.drawRightString(W - MARGIN, 8.5 * mm, f"Page {document.page}")
        canvas.restoreState()

    frame = Frame(MARGIN, 18 * mm, CONTENT_W, H - 34 * mm, id="body", leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    doc.addPageTemplates([PageTemplate(id="main", frames=[frame], onPage=footer)])
    doc.build(story)
    print(OUT)


if __name__ == "__main__":
    build()
