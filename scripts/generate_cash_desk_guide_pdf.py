"""Build the Finance Paymob guide for the cash desk team (PDF, plain language)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from generate_sales_agent_guide_pdf import (  # noqa: E402  (same look as the other guides)
    CONTENT_W, GREEN_BG, H, LINE, MARGIN, MUTED, NAVY, S, TEAL, AMBER, W,
    BaseDocTemplate, Frame, PageTemplate, Paragraph, Spacer, Table, TableStyle,
    bullets, callout, colors, mm, tag, table, P,
)

OUT = Path(__file__).resolve().parents[1] / "docs" / "Finance Paymob - Cash Desk Guide.pdf"


def steps(items: list[str]) -> list:
    return [Paragraph(text, S["bullet"], bulletText=f"{n}.") for n, text in enumerate(items, 1)]


def cover() -> list:
    band = Table(
        [[[Paragraph("Cash Desk Guide", S["title"]), Spacer(1, 8),
           Paragraph("How to take a payment at the desk, record it, and hand in the cash. Simple steps, "
                     "one screen at a time.", S["subtitle"])]]],
        colWidths=[CONTENT_W])
    band.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), NAVY),
        ("LEFTPADDING", (0, 0), (-1, -1), 16), ("RIGHTPADDING", (0, 0), (-1, -1), 16),
        ("TOPPADDING", (0, 0), (-1, -1), 20), ("BOTTOMPADDING", (0, 0), (-1, -1), 20),
    ]))
    return [band, Spacer(1, 5), P("Learners Point &nbsp;·&nbsp; Internal use &nbsp;·&nbsp; December 2026", "small"),
            Spacer(1, 10)]


def journey() -> Table:
    rows_src = [
        ("1", "Customer", NAVY, "Opens the email link (first cash payment only)",
         "Fills in name, email and phone, and accepts the terms."),
        ("2", "You", TEAL, "Find the case in <b>Open</b> and press Claim",
         "The case becomes yours. Nobody else can take it."),
        ("3", "You", TEAL, "Take the money and choose Cash or POS",
         "Take exactly the amount shown as Due."),
        ("4", "You", TEAL, "Upload a clear photo and press Confirm",
         "A photo of the cash, or of the POS slip."),
        ("5", "Automatic", MUTED, "Payment recorded, invoice sent, Bitrix updated",
         "You do nothing. The case moves to <b>Collected</b>."),
        ("6", "You", TEAL, "Hand the cash to the office or bank, then record the deposit",
         "Use the <b>Deposits</b> screen."),
    ]
    rows = [[P(f"<b>{n}</b>", "num"), tag(who.upper(), col),
             [Paragraph(f"<b>{title}</b>", S["cell"]), Paragraph(text, S["small"])]]
            for n, who, col, title, text in rows_src]
    t = Table(rows, colWidths=[10 * mm, 25 * mm, CONTENT_W - 35 * mm])
    t.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LINEBELOW", (0, 0), (-1, -2), 0.5, LINE),
        ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ("BOX", (0, 0), (-1, -1), 0.6, LINE),
        ("BACKGROUND", (0, 0), (-1, -1), colors.white),
    ]))
    return t


def build() -> None:
    story: list = cover()

    story += [
        P("1. What you do", "h1"),
        P("Some customers pay in <b>cash</b> or by <b>card machine (POS)</b> at the office. "
          "When that happens, a case appears on your screen. You take the payment, record it in the app, "
          "and later hand the cash in. <b>The system does everything else</b>: the receipt, the invoice and the "
          "update in Bitrix."),
        Spacer(1, 6),
        journey(),
        Spacer(1, 6),
        callout("info", "Cash or POS?",
                "<b>Cash</b> is notes and coins. It goes into your <b>Cash in hand</b>, and you must hand it in later. "
                "<b>POS</b> is a payment on the card machine at the desk. It is not cash, so it does <b>not</b> add to "
                "your cash in hand. Always choose the one that really happened."),
    ]

    story += [
        P("2. Signing in and the three screens", "h1"),
        *steps([
            "Open the Cash Desk web address your manager gave you.",
            "Type your email and password. If you cannot sign in, ask your manager.",
        ]),
        Spacer(1, 4),
        table([
            ["Screen", "What it is for"],
            ["Collections", "Your main screen. Take payments here. It also shows your cash numbers."],
            ["Collected from", "A list of desk payments: the employee, the customer and the amount."],
            ["Deposits", "Record the cash you handed to the office or the bank."],
        ], [0.25, 0.75]),
        Spacer(1, 3),
        callout("warn", "If you see a banner saying \"Test data\"",
                "Nothing on the screen is real money. Do not take real payments from a test screen. Ask your manager."),
    ]

    story += [
        P("3. Taking a payment, step by step", "h1"),
        P("3.1 &nbsp;Find the case", "h2"),
        P("On <b>Collections</b> there are three tabs:"),
        *bullets([
            "<b>Open</b>: cases nobody has claimed yet.",
            "<b>Claimed</b>: cases you claimed and have not finished.",
            "<b>Collected</b>: cases you finished.",
        ]),
        P("Click the customer's case. A window opens with the customer name, the course, the installment (I1 is the first), "
          "the <b>amount due</b>, the course total, what was paid and what is left, and the phone and email."),
        P("Check that the person at your desk is the same customer, and that the amount due is what they expect to pay."),

        P("3.2 &nbsp;Check the form fill", "h2"),
        P("For the <b>first</b> cash payment, the customer must first open the email link, fill in their details and accept "
          "the terms. Until they do, the case shows <b>Form fill incomplete</b> and the Claim button is grey."),
        callout("stop", "Do not take the money yet",
                "If the form fill is incomplete, ask the customer to open the email we sent and finish it. "
                "Then press reload. The later installments need no new form."),

        P("3.3 &nbsp;Claim it", "h2"),
        P("Press <b>Claim this collection</b>. The case is now yours and moves to the <b>Claimed</b> tab. "
          "If someone else claimed it first, the app tells you."),

        P("3.4 &nbsp;Choose Cash or POS and take the payment", "h2"),
        *bullets([
            "Press <b>Cash</b> if you take notes and coins.",
            "Press <b>POS machine</b> if the customer pays on the card machine.",
            "Take <b>exactly the amount shown as Due</b>. The app records that amount.",
        ]),
        callout("warn", "The customer wants to pay a different amount?",
                "Do not confirm. Ask your manager first. The app records the amount due, so a different amount "
                "would not match what you hold."),

        P("3.5 &nbsp;Upload a photo", "h2"),
        *bullets([
            "<b>Cash:</b> a clear photo of the cash you received.",
            "<b>POS:</b> a clear photo or screenshot of the POS slip or the successful payment screen.",
            "The file can be a JPG, PNG, WEBP or PDF, up to 8 MB.",
            "The photo must be sharp and show the whole thing. Your manager looks at it later.",
        ]),

        P("3.6 &nbsp;POS only: type the transaction number", "h2"),
        P("After you choose POS, a box <b>POS transaction number</b> appears. Look at the POS slip and type the "
          "transaction number into the box. Then press <b>Check with Paymob</b>."),
        *bullets([
            "<b>Green \"Received\":</b> Paymob confirms the payment came in for the right amount. Go on and confirm.",
            "<b>Yellow \"Not confirmed\":</b> read the message. <b>Look at the slip again and check the number.</b> "
            "Type it again. If the number is right and it still says not confirmed, the money may not have been received. "
            "Do not hand over the course. Tell your manager.",
            "Use the number from the slip of <b>this</b> payment only. A number that was used before is refused.",
        ]),
        callout("info", "Your manager may set this in two ways",
                "Sometimes the app only <b>warns</b> you, and you can still confirm. Sometimes it <b>blocks</b> you until "
                "Paymob confirms the payment. Your result is saved with the case, and the manager can see it."),

        P("3.7 &nbsp;Confirm", "h2"),
        P("Press <b>Confirm cash received</b> (or <b>Confirm POS payment</b>). The button stays grey until you add a photo. "
          "The screen shows progress while the invoice is sent. When it finishes, the case is in <b>Collected</b>. "
          "<b>Press it only once.</b>"),
        callout("stop", "You cannot undo a confirm",
                "If you chose Cash instead of POS (or the other way), or confirmed by mistake, tell your manager right away. "
                "You cannot change it yourself."),
    ]

    story += [
        P("4. Your numbers", "h1"),
        P("The boxes at the top of <b>Collections</b> show your money:"),
        table([
            ["Box", "What it means"],
            ["Cash collected", "All the cash you have taken."],
            ["POS collected", "Payments you took on the card machine. They are not in your cash in hand."],
            ["Cash in hand", "Cash you took that you have <b>not</b> handed in yet."],
            ["Deposited", "Cash you already handed in and recorded."],
            ["Left to deposit", "What you still must hand in. This is the same as Cash in hand."],
        ], [0.27, 0.73]),
        Spacer(1, 3),
        callout("tip", "A simple check",
                "At the end of the day, count the cash in your drawer. It must be equal to <b>Cash in hand</b> on the screen. "
                "If it is not, tell your manager before you go home."),
    ]

    story += [
        P("5. Handing in the cash (Deposits)", "h1"),
        *steps([
            "Hand the cash to the office or the bank. Keep the slip or the receipt.",
            "Open <b>Deposits</b> in the menu.",
            "Type the <b>amount in AED</b> you handed in. Add a short note if useful, for example the bank slip number.",
            "Press the button to record it.",
        ]),
        Spacer(1, 3),
        *bullets([
            "You can only record up to your <b>Cash in hand</b>. If you type more, the app refuses.",
            "Record the deposit on the <b>same day</b>. Your manager sees it and checks it.",
            "The list on the screen shows your deposits with the date, the amount and the note.",
            "A deposit is not a customer payment. It only moves your cash from \"in hand\" to \"deposited\".",
        ]),
    ]

    story += [
        P("6. When something does not work", "h1"),
        table([
            ["What you see", "What to do"],
            ["Claim button grey: \"Form fill incomplete\"",
             "The customer has not filled the email form yet. Ask them to open the email and finish it."],
            ["\"Already claimed by another employee\"", "Someone else has this case. Choose another case."],
            ["The Confirm button is grey", "Add the photo first. Also check that the form fill is complete."],
            ["POS: \"Paymob has no payment with this number\"", "Check the number on the slip and type it again. If it is right, the payment may not have arrived. Tell your manager."],
            ["POS: \"Paymob shows ... but you are collecting ...\"", "The slip amount is different from the amount due. Do not confirm. Tell your manager."],
            ["POS: \"Could not check with Paymob right now\"", "Wait a moment and press Check again."],
            ["\"Only JPG, PNG, WEBP, or PDF\"", "Take a new photo with the camera, or save the picture as JPG or PNG."],
            ["\"File too large (max 8MB)\"", "Take the photo again at a lower quality, or send a smaller PDF."],
            ["\"Deposit ... exceeds cash on hand\"", "The amount is higher than your cash in hand. Check the number and try again."],
            ["The case is not on your screen", "Reload the page. A case appears only when the payment mode in Bitrix is Cash."],
            ["Customer paid the wrong amount, or you chose the wrong method", "Do not try to fix it. Tell your manager."],
            ["You cannot sign in", "Ask your manager. The account may be switched off, or the password needs a reset."],
        ], [0.4, 0.6]),
    ]

    story += [
        P("7. Do and do not", "h1"),
        Table([[
            [P("<b>Do</b>", "cellb"), Spacer(1, 3), *bullets([
                "Check the customer and the amount due before you take money.",
                "Take a clear, full photo every time.",
                "Choose Cash or POS exactly as it happened.",
                "Record your deposit the same day.",
                "Count your cash every evening.",
                "Tell your manager about any difference at once.",
            ])],
            [P("<b>Do not</b>", "cellb"), Spacer(1, 3), *bullets([
                "Take money before the form fill is complete.",
                "Confirm without the real payment in your hand.",
                "Press Confirm twice.",
                "Share your password or let another person use your account.",
                "Keep cash for days without depositing it.",
                "Use the Test data screen for real money.",
            ])],
        ]], colWidths=[CONTENT_W / 2, CONTENT_W / 2], style=TableStyle([
            ("BOX", (0, 0), (-1, -1), 0.6, LINE), ("LINEAFTER", (0, 0), (0, -1), 0.6, LINE),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BACKGROUND", (0, 0), (0, -1), GREEN_BG),
            ("LEFTPADDING", (0, 0), (-1, -1), 10), ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ("TOPPADDING", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ])),
        Spacer(1, 8),
        callout("info", "Who to ask",
                "Your finance manager helps with passwords, mistakes and any difference in the cash. "
                "Say which customer and which case it was."),
    ]

    doc = BaseDocTemplate(str(OUT), pagesize=(W, H), leftMargin=MARGIN, rightMargin=MARGIN, topMargin=16 * mm,
                          bottomMargin=18 * mm, title="Cash Desk Guide", author="Learners Point")

    def footer(canvas, document) -> None:
        canvas.saveState()
        canvas.setStrokeColor(LINE)
        canvas.line(MARGIN, 13 * mm, W - MARGIN, 13 * mm)
        canvas.setFont("Helvetica", 8.2)
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN, 8.5 * mm, "Cash Desk Guide  |  Learners Point  |  Internal use")
        canvas.drawRightString(W - MARGIN, 8.5 * mm, f"Page {document.page}")
        canvas.restoreState()

    frame = Frame(MARGIN, 18 * mm, CONTENT_W, H - 34 * mm, id="body", leftPadding=0, rightPadding=0,
                  topPadding=0, bottomPadding=0)
    doc.addPageTemplates([PageTemplate(id="main", frames=[frame], onPage=footer)])
    doc.build(story)
    print(OUT)


if __name__ == "__main__":
    build()
