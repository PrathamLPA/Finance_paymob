"""Build the Finance Paymob guide for the finance manager (PDF, plain language)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from generate_sales_agent_guide_pdf import (  # noqa: E402  (reuse the same look)
    CONTENT_W, GREEN, GREEN_BG, H, LINE, MARGIN, MUTED, NAVY, S, TEAL, AMBER, W,
    BaseDocTemplate, Frame, KeepTogether, PageBreak, PageTemplate, Paragraph, ParagraphStyle,
    Spacer, Table, TableStyle, bullets, callout, colors, mm, tag, table, P,
)

OUT = Path(__file__).resolve().parents[1] / "docs" / "Finance Paymob - Finance Manager Guide.pdf"


def steps(items: list[str]) -> list:
    out = []
    for n, text in enumerate(items, 1):
        out.append(Paragraph(text, S["bullet"], bulletText=f"{n}."))
    return out


def cover() -> list:
    band = Table(
        [[[Paragraph("Finance Manager Guide", S["title"]), Spacer(1, 8),
           Paragraph("What you can see, what you can do, and what to check every day in the Finance Paymob "
                     "Cash Desk.", S["subtitle"])]]],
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

    # ── 1 ────────────────────────────────────────────────────────────────────
    story += [
        P("1. Finance controls", "h1"),
        P("The customer pays. The system records the payment, sends the invoice and updates Bitrix. "
          "<b>You are the person who makes sure the money is real and the numbers are right.</b> "
          "You check the money that comes in, you approve what needs approval, and you keep an eye on the cash "
          "your team holds."),
        Spacer(1, 4),
        table([
            ["You can", "You cannot"],
            [P("See every payment: online, cash, card machine (POS) and bank transfer.<br/>"
             "See who is overdue, who pays soon, and how much is left (Receivables).<br/>"
             "Approve or reject bank transfers.<br/>"
             "Approve payments in the Finance check (when it is switched on).<br/>"
             "Resend an invoice or create one that is missing.<br/>"
             "See who holds cash and how much is left to deposit.<br/>"
             "See all deposits, and export lists to Excel.<br/>"
             "Add, switch off or delete cash desk employees.<br/>"
             "Approve or reject a price or a payment plan from the approval email.", "cell"),
             P("Add or change other finance managers or admins.<br/>"
             "Reset anyone's password.<br/>"
             "Switch the Finance check on or off.<br/>"
             "Change settings, terms and policy, or payment links.<br/>"
             "Collect cash yourself or claim a collection (that is the employees' task).<br/>"
             "Change an amount that was already recorded.<br/><br/>"
             "<b>For these, ask the admin.</b>", "cell")],
        ], [0.5, 0.5], zebra=False),
        Spacer(1, 6),
    ]

    # ── 2 ────────────────────────────────────────────────────────────────────
    story += [
        P("2. Signing in and finding your way", "h1"),
        *steps([
            "Open the Cash Desk web address your admin gave you and go to the sign-in page.",
            "Type your email and password. The admin created this account for you.",
            "You land on the <b>Overview</b>. The menu on the left (or at the top on a phone) has everything you use.",
        ]),
        Spacer(1, 4),
        table([
            ["Menu item", "What it is for"],
            ["Overview", "Numbers for today: cash, deposits, pending collections and the team."],
            ["Transactions", "Every payment. Search, filter, open, resend invoices, export."],
            ["Receivables", "Who still owes money, who is overdue, and who has paid."],
            ["Cash queue", "Cash collections waiting for an employee or being handled."],
            ["Collected from", "Each desk payment: the employee, the customer and the amount."],
            ["Bank transfers", "Receipts that customers uploaded. You approve or reject them."],
            ["Deposits", "Cash that employees handed in to the office or the bank."],
            ["Employees", "Your cash desk team, their balances, and adding people."],
            ["Finance check", "Payments waiting for your release (only when the admin switched the check on)."],
        ], [0.25, 0.75]),
        Spacer(1, 4),
        callout("warn", "If you see a banner saying \"Test data\"",
                "Nothing on the screen is real money. The admin is practising or testing. Do not approve or "
                "report anything from a test screen as a real payment."),
    ]

    # ── 3 ────────────────────────────────────────────────────────────────────
    story += [
        P("3. Your daily routine", "h1"),
        P("A few short checks. Together they take about ten minutes."),
        Spacer(1, 3),
        table([
            ["When", "What to do", "Where"],
            ["Morning", "Open <b>Receivables</b>, press <b>Overdue</b> and sort by days overdue. Pass the late customers to the sales team.", "Receivables"],
            ["Morning", "Look at <b>Pending collections</b> and <b>Cash on hand</b>. Open the <b>Cash queue</b>: is any "
             "collection still <b>open</b> (nobody claimed it)? Tell the team.", "Overview, Cash queue"],
            ["Morning", "Open <b>Bank transfers</b>. Review every receipt marked <b>pending review</b> and approve or reject it. "
             "The customer is waiting.", "Bank transfers"],
            ["Morning", "If the Finance check is on, open <b>Finance check</b> and release the payments waiting there.",
             "Finance check"],
            ["During the day", "Answer approval emails (price below the minimum, or an unusual installment plan). "
             "The link is only valid for a limited time.", "Your email"],
            ["End of day", "Open <b>Employees</b>. Look at <b>Left</b> for each person. Cash that stays with an employee "
             "for days should be deposited. Check <b>Deposits</b> for today's deposits.", "Employees, Deposits"],
            ["End of day", "Open <b>Transactions</b> for <b>Today</b>. Any payment with <b>Invoice missing</b>? "
             "Open it and create and send the invoice.", "Transactions"],
        ], [0.15, 0.62, 0.23]),
    ]

    # ── 4 ────────────────────────────────────────────────────────────────────
    story += [
        P("4. The screens, one by one", "h1"),
        P("4.1 &nbsp;Overview", "h2"),
        P("The first page after you sign in. It answers: how much money is where?"),
        table([
            ["Box", "What it means"],
            ["Cash on hand", "Physical cash that employees collected and have <b>not</b> deposited yet."],
            ["Total deposited", "Cash already handed in to the office or the bank."],
            ["Pending collections", "Cash collections that are open or claimed but not collected yet."],
            ["Cash collected", "All cash the desk collected."],
            ["POS collected", "Payments on the desk card machine. This is <b>not</b> part of the cash an employee holds."],
            ["Online collected", "Payments made online (card, Tabby, Tamara)."],
            ["Active employees", "How many cash desk people can sign in."],
        ], [0.27, 0.73]),
        Spacer(1, 3),
        P("Under the boxes, a table lists each collector with what they collected. "
          "The <b>Quick navigation</b> buttons at the bottom open the other screens."),

        P("4.2 &nbsp;Transactions", "h2"),
        P("Every payment ever recorded. Use it to answer any question like \"did this customer pay?\"."),
        *bullets([
            "<b>Period:</b> Today, This week, This month, or Custom dates.",
            "<b>Search:</b> type part of the customer name or the course.",
            "<b>Sort</b> by paid date, amount, customer, channel or course.",
            "<b>Export</b> the list you are looking at to Excel.",
            "Each row shows the channel, the amount, how much is paid and how much is left, the invoice status and who collected it.",
        ]),
        P("Click a row to open its details: paid time, amount, course total, amount paid, what remains, email, "
          "the collector, the transaction reference and the invoice number."),
        callout("info", "The invoice badge",
                "<b>Invoice sent</b> (green): all done. <b>Invoice missing</b> (yellow): the payment is recorded but the invoice "
                "was not made or not delivered. Open the row and press <b>Create &amp; send invoice</b>. "
                "For a payment that already has an invoice, the same button says <b>Resend invoice</b>. It creates the "
                "invoice if it is missing, puts it on the Bitrix timeline and emails the customer."),

        P("4.3 &nbsp;Receivables (who still owes money)", "h2"),
        P("One line for each order. Use it to see <b>who is late, who pays soon, who has paid, and how much is left</b>. "
          "Transactions shows payments that arrived. Receivables shows money that has not arrived yet."),
        table([
            ["Status", "Meaning"],
            ["<b>Overdue</b> (red)", "An installment's due date has passed and it is not fully paid. It also shows how many days late."],
            ["<b>Due soon</b> (yellow)", "The next installment is due in the next 7 days."],
            ["<b>On track</b>", "The next installment is later than 7 days and nothing is late."],
            ["<b>Fully paid</b> (green)", "Nothing is left to pay."],
            ["<b>No plan</b>", "The order has a balance but no installment plan was saved."],
        ], [0.3, 0.7]),
        Spacer(1, 3),
        *bullets([
            "<b>The four boxes at the top:</b> still to collect, overdue amount, due in 7 days, and fully paid.",
            "<b>Status buttons</b> show how many people are in each group. Press one to see only that group.",
            "<b>Dates</b> filter the <b>next due date</b>. Choose This week to see who must pay this week.",
            "<b>Search</b> by name, email, phone, course or lead number. <b>Sort</b> by days overdue, amount left, next due date or total.",
            "<b>Click a line</b> to see the email, the phone number and every installment with its date, amount and status.",
            "<b>Export Excel</b> saves the list you are looking at, for example to send a list of late customers to sales.",
        ]),
        callout("tip", "A good habit",
                "Open Receivables each morning, press <b>Overdue</b>, and sort by <b>Days overdue</b>. "
                "The people who are latest are at the top. Contact them or pass the list to the sales team."),
        callout("info", "How the numbers are worked out",
                "The system adds up everything recorded as paid for the order and compares it with the installments in "
                "order. An installment is paid when the money recorded covers it and all the ones before it. "
                "If a customer paid only part, the screen shows how much of that installment is still left."),

        P("4.4 &nbsp;Cash queue", "h2"),
        P("All the cash collections that are not finished yet. You <b>watch</b> this screen. Employees claim and "
          "collect the cash."),
        *bullets([
            "<b>Open</b> = nobody has claimed it yet.",
            "<b>Claimed</b> = an employee took it and is handling the handover.",
            "Click a row to see the customer, the installment, the amount due, how much is paid and left, and the photo "
            "that was uploaded when the cash was recorded.",
        ]),
        callout("tip", "What to look for",
                "A collection that stays <b>open</b> for a long time means customers are waiting for someone. "
                "A <b>claimed</b> collection that never finishes means an employee forgot it. Ask them.", ),

        P("4.5 &nbsp;Collected from", "h2"),
        P("A simple list of desk payments. Each line is one payment: the employee, the customer and the amount. "
          "Use it to check who took money from whom."),
    ]

    story += [
        P("4.6 &nbsp;Bank transfers (you decide)", "h2"),
        P("A customer who pays by bank transfer uploads a photo or PDF of the transfer receipt. "
          "<b>Nothing is paid until you approve it.</b>"),
        *steps([
            "Open <b>Bank transfers</b>. Rows marked <b>pending review</b> need you.",
            "Click a row. Read the details on the left: the installment, the amount due, the course total, what is paid and what is left.",
            "Look at the receipt on the right. Press the picture to see it full screen.",
            "Check three things: the <b>amount</b> matches the amount due, the <b>customer name</b> is right, and the <b>date</b> "
            "and bank look real.",
            "Write a short note in the review box. It is optional for Approve, and <b>you should always write one for Reject</b>.",
            "Press <b>Approve</b> or <b>Reject</b>.",
        ]),
        Spacer(1, 3),
        table([
            ["Your choice", "What the system does"],
            ["<b>Approve</b>", "The payment is recorded, the invoice is made and sent, and Bitrix is updated. This takes a few "
             "seconds and the screen shows its progress."],
            ["<b>Reject</b>", "Nothing is recorded. The customer is asked to upload a new receipt. Tell them why in your note."],
        ], [0.2, 0.8]),
        Spacer(1, 3),
        callout("stop", "Do not approve if",
                "the amount is different from the amount due, the receipt is blurry or cut off, the name is not the "
                "customer's, or you are not sure. Reject with a clear reason instead. It is much easier to ask for a "
                "new receipt than to take back an approval."),

        P("4.7 &nbsp;Deposits", "h2"),
        P("Cash that employees handed in to the office or the bank. <b>Employees record their own deposits.</b> "
          "You see them here, with the date, the employee, the amount, a note, and who recorded it."),
        *bullets([
            "Filter by period, sort the list, and <b>export to Excel</b> for your records.",
            "A deposit is <b>not</b> a customer payment. It only moves cash from \"on hand\" to \"deposited\".",
        ]),

        P("4.8 &nbsp;Employees (your cash desk team)", "h2"),
        P("Your people, with their money numbers."),
        table([
            ["Column", "Meaning"],
            ["On hand", "Cash the employee collected minus what they already deposited."],
            ["Deposited", "Total cash the employee handed in."],
            ["Left", "What they still must deposit. Same as on hand."],
        ], [0.2, 0.8]),
        Spacer(1, 3),
        P("<b>Add a person:</b> fill in the name, email and a password on the left and press <b>Create employee</b>. "
          "Give them the password in person or by a safe message. They sign in with their email."),
        *bullets([
            "<b>Deactivate</b>: the person can no longer sign in, and all their records stay. Use this when someone leaves. "
            "<b>Activate</b> brings them back.",
            "<b>Delete</b>: removes the account for good. It works <b>only</b> for an account that was never used. "
            "If the person ever collected or deposited cash, the system refuses and tells you to deactivate instead.",
            "Cannot sign in or forgot the password? Ask the admin to set a new one. You cannot reset passwords yourself.",
        ]),
        callout("warn", "Before deactivating someone",
                "Check that their <b>Left</b> number is 0. If they still hold cash, get it deposited first."),
    ]

    story += [
        P("4.9 &nbsp;Finance check", "h2"),
        P("This is an extra safety step. The <b>admin</b> switches it on or off, and can choose it for each payment type "
          "(online card, Tabby, Tamara, bank transfer, cash, POS). "
          "The screen shows a badge: <b>Check required</b> or <b>Check off</b>, and how many payments are waiting."),
        table([
            ["Switch", "What happens to a new payment"],
            ["<b>On</b>", "The money is recorded, but the invoice and the Bitrix update <b>wait for you</b>. "
             "Each waiting payment shows the customer, the channel (cash, POS, bank transfer or online) and the amount."],
            ["<b>Off</b>", "Everything continues on its own. Only payments that were already waiting still need your decision."],
        ], [0.15, 0.85]),
        Spacer(1, 3),
        table([
            ["Your choice", "What happens"],
            ["<b>Approve</b>", "The invoice is sent and Bitrix is updated (paid status and the next step)."],
            ["<b>Reject</b>", "The money stays recorded, but the invoice and the Bitrix steps are skipped. "
             "Use this only when something is wrong, and tell the admin."],
        ], [0.15, 0.85]),
        Spacer(1, 3),
        P("Before you approve, compare the payment with what you can see elsewhere: the cash photo or the bank receipt, "
          "and the amount in <b>Transactions</b>."),

        P("4.10 &nbsp;Approval emails (price and payment plan)", "h2"),
        P("Sometimes a sales agent cannot send a payment link until a manager agrees. This happens when the selling price "
          "is <b>below the minimum price</b> in the catalog, when the course has <b>no minimum price</b> in the catalog, "
          "or when the installment plan breaks the rules (for example the first payment is too small or the dates are too far apart)."),
        P("The approval email goes to the manager set for that agent. If you receive it:"),
        *steps([
            "Open the link in the email. It shows each course with the selling price and the catalog minimum, and the installment plan.",
            "Courses that are fine are listed as <b>already OK</b>. Each problem is a separate card marked <b>Needs attention</b>.",
            "For each card press <b>Approve</b> (accept it as it is), or <b>Reject</b>. Reject opens fields where you type "
            "the price or the installment amounts and dates you prefer. The sales agent is told.",
            "When every card is approved, press <b>Send payment link</b>. The customer gets the link.",
            "You can add a note with your reason. Always add one when you reject.",
        ]),
        Spacer(1, 3),
        callout("warn", "The link expires",
                "An approval link works for 72 hours (unless the admin changed it). After that, ask the sales agent to request "
                "it again. A request can only be decided once."),
    ]

    # ── 5 ────────────────────────────────────────────────────────────────────
    story += [
        P("5. Words you will see", "h1"),
        table([
            ["Word", "Meaning"],
            ["Channel", "How the customer paid: online, cash, POS or bank transfer."],
            ["Cash", "Real money the employee holds. It counts in <b>Cash on hand</b> until it is deposited."],
            ["POS", "Paid by card on the desk machine. It is not physical cash, so it is <b>not</b> in Cash on hand."],
            ["Installment (I1, I2, I3)", "One part of a payment plan. I1 is the first payment."],
            ["Due amount", "The amount the customer must pay for this installment."],
            ["Course total / Paid / Remaining", "The full price, what was paid so far, and what is still owed."],
            ["Claimed", "An employee took this cash collection and is handling it."],
            ["Pending review", "A bank transfer receipt that waits for your decision."],
            ["Left to deposit", "Cash an employee still holds."],
            ["Zoho invoice", "The invoice number made in the accounting system."],
        ], [0.3, 0.7]),
    ]

    # ── 6 ────────────────────────────────────────────────────────────────────
    story += [
        P("6. When something looks wrong", "h1"),
        table([
            ["What you see", "What to do"],
            ["A customer says they paid, but the payment is not in Transactions",
             "Search the name in <b>Transactions</b> (This month). Then check <b>Bank transfers</b> for a receipt waiting. "
             "For cash, check the <b>Cash queue</b>."],
            ["Invoice missing on a payment", "Open it and press <b>Create &amp; send invoice</b>. If it fails again, tell the admin."],
            ["A cash collection stays open", "Ask the team who will take it. Open collections are waiting to be claimed."],
            ["An employee's Left number is high", "Ask them to deposit and record it. Check the <b>Deposits</b> list afterwards."],
            ["The numbers on the screen look old", "Reload the page. The screens read live data each time you open them."],
            ["You cannot sign in", "Ask the admin. Your account may be switched off or your password must be reset."],
            ["The approval link says invalid or expired", "Ask the sales agent to request approval again."],
            ["You were asked to approve a test payment", "Check for the <b>Test data</b> banner. Do not treat it as real money."],
        ], [0.38, 0.62]),
    ]

    # ── 7 ────────────────────────────────────────────────────────────────────
    story += [
        P("7. Do and do not", "h1"),
        Table([[
            [P("<b>Do</b>", "cellb"), Spacer(1, 3), *bullets([
                "Check the receipt amount against the amount due, every time.",
                "Write a clear note when you reject.",
                "Open the Overview at the start and the end of the day.",
                "Deactivate people who leave, after their cash is deposited.",
                "Export to Excel for month-end records.",
                "Tell the admin about anything that looks wrong.",
            ])],
            [P("<b>Do not</b>", "cellb"), Spacer(1, 3), *bullets([
                "Approve a transfer you are unsure about.",
                "Share your password or let someone use your account.",
                "Delete an account to \"fix\" a problem. Deactivate it.",
                "Reject a payment just to stop seeing it.",
                "Treat the Test data screen as real money.",
                "Approve a price below the minimum without a reason in the note.",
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
                "For accounts, passwords, the Finance check switch, settings or anything that does not work, contact your "
                "admin. Say which screen you were on and which customer or payment it was."),
    ]

    doc = BaseDocTemplate(str(OUT), pagesize=(W, H), leftMargin=MARGIN, rightMargin=MARGIN, topMargin=16 * mm,
                          bottomMargin=18 * mm, title="Finance Manager Guide", author="Learners Point")

    def footer(canvas, document) -> None:
        canvas.saveState()
        canvas.setStrokeColor(LINE)
        canvas.line(MARGIN, 13 * mm, W - MARGIN, 13 * mm)
        canvas.setFont("Helvetica", 8.2)
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN, 8.5 * mm, "Finance Manager Guide  |  Learners Point  |  Internal use")
        canvas.drawRightString(W - MARGIN, 8.5 * mm, f"Page {document.page}")
        canvas.restoreState()

    frame = Frame(MARGIN, 18 * mm, CONTENT_W, H - 34 * mm, id="body", leftPadding=0, rightPadding=0,
                  topPadding=0, bottomPadding=0)
    doc.addPageTemplates([PageTemplate(id="main", frames=[frame], onPage=footer)])
    doc.build(story)
    print(OUT)


if __name__ == "__main__":
    build()
