# One card per course (leads with 2+ courses)

> **Retired (1 Dec 2026).** Finance in this portal runs per order on the Sales card's
> stages (instalment robots and revenue/balance webhooks), so one Sales card per course
> made by the app would count revenue three times or not at all. Multi-course orders use
> the **cross-sell split** below instead. The switch is no longer shown in Settings.


## What it does

Today Bitrix robots make **one** set of cards when a lead is won, whatever the number of
courses: Sales, General, Finance, Balance Due, B2C Operations, Current Revenue (twice) and,
through bitrix-cleanup, Account Management. A lead with 3 courses gets one Ops card for
all 3.

With this option **on**, when a lead with **2 or more courses** is paid and every course
has its admission details, the app makes the cards itself:

| Card | How many | What is on it |
|---|---|---|
| Sales | one per course | that course's products and price, its share of the payment (split by price), its admission details, every lead field, LEAD_ID |
| B2C Ops | one per course | the same as its Sales card, the Ops person for that course, a link to its Sales card |
| Finance | one | every product, the full total and full payment, every lead field, invoice and payment proof |
| Balance Due | one | same as Finance |
| Current Revenue | one | same as Finance |
| General | one | same as Finance |
| Account Management | one, new students only | made the way bitrix-cleanup makes it: contact only, owner Account Management, stage New Account Assigned, Contact Classification AM Contact. A returning student keeps their card and gets a "New purchase" note |

- **Contact.** Every card sits on the lead's contact.
- **Lead fields.** Every lead field goes onto the matching deal field: 249 lead fields, worked
  out from 150 real conversions. The map is in `backend/app/content/lead_to_deal_fields.json`.
- **Afterwards.** The lead then moves to Deal Won.
- **Single-course leads,** and every lead while the option is off, go through the robots
  exactly as before.
- **Safe to retry.** Each card is recorded in the `workflow_cards` table and carries its own
  key in Bitrix, so a retry or a restart never makes a card twice.

## Switching it on (off by default)

1. **Create the two marker fields** (needs your approval):
   `python backend/scripts/create_course_card_fields.py --create`
2. **Railway** (backend), then redeploy:
   ```
   BITRIX_FIELD_DEAL_CARD_KEY=UF_CRM_LP_CARD_KEY
   BITRIX_FIELD_LEAD_CARDS_BY_APP=UF_CRM_LP_CARDS_BY_APP
   ```
3. **Bitrix robots.** Add one condition to every robot that converts a lead or creates or
   copies a deal:
   - On the **lead** robots (Deal Won / conversion): *Cards made by Finance app* **is empty**.
   - On the **Sales pipeline** robots that copy into General, Finance, Balance Due, B2C
     Operations and Current Revenue: *Finance app card key* **is empty**.
   - The robot that copies into **Account Management** gets the same condition: the app
     makes the new student's one AM card itself. (Leads without the marker still get theirs
     from the robot, and bitrix-cleanup merges copies as today.)

   Leads without the marker behave exactly as today.
4. **Staff app:** Settings → **One card per course** → switch on. The switch stays
   locked until steps 1 and 2 are done.

## Test

On a test lead:
1. Add 2–3 courses and fill their admission details.
2. Pay it (or record cash).
3. Check:
   - The lead is at **Deal Won**.
   - There are 2–3 Sales and 2–3 B2C Ops cards (titles end with the course name), plus one
     Finance, Balance Due, Current Revenue and General card.
   - All the cards are on the same contact.
   - Settings → One card per course lists them with links.
   - **No** extra robot-made cards appeared. If some did, a robot is missing its condition.

# Cross-sell split (leads with 2+ courses)

A separate switch in Settings, off by default. When a paid lead with several courses
reaches Deal Won (every course has its admission details):

- **The parent lead keeps its first course** (with its lab / study material) and its share
  of the payment.
- **Every other course becomes a new lead** with the **parent's name as it is** and **Source = Cross Sell** (`CROSSSELL_SOURCE_ID`, 46 on this portal) with:
  - every field of the parent (contact, company, source, phone and email, every custom
    field) and its file fields (payment proof, invoice);
  - that course's products and price, and its share of the payment (split by course price);
  - that course's admission details, so nobody is asked for them again;
  - a timeline comment with the payment summary, then a copy of every comment on the
    parent's timeline with its attached files;
  - the "Cross-sell of lead" key (`LP-<parent>-xs-<n>`).
- **The trigger:** each new lead goes through the same Bitrix trigger as the parent, so the
  robots make its cards like any paid lead's.
- **Safe to retry:** the split is recorded in `lead_splits`, so a retry or restart never
  makes a lead twice, copies comments twice or triggers twice.

## Setup

1. Create the field (with the others): `python backend/scripts/create_course_card_fields.py --create`
2. Railway: `BITRIX_FIELD_LEAD_CROSSSELL_KEY=UF_CRM_LP_CROSSSELL_KEY`
3. **bitrix-cleanup (to change later):** leave leads alone that have the "Cross-sell of lead"
   field set (or Source = Cross Sell). Until then it may classify them as
   Repeated and re-route their owner.
4. Settings → **Cross-sell split** → on.

## Not covered yet

- **Later instalments** are recorded on the parent lead's cards. The cross-sell leads' cards
  keep the first payment's share.
- **Emails, calls and other activities** stay on the parent. Only timeline comments and
  their files are copied.

## How a split order ends up (final design, 1 Dec 2026)

| Card | How many | Made by |
|---|---|---|
| Leads | 1 parent (first course) + 1 "Cross Sell"-source lead (parent's name) per other course | our app |
| Sales | 1 per lead (= per course) | robots |
| B2C Ops | 1 per course, with that course's admission details | robots |
| AM | 1 per student | robots + bitrix-cleanup |
| Finance, Balance Due, Current Revenue, General | **1 per order** | robots (parent's Sales only) + our app completes them |

- **Parent lead.** It keeps the **whole order's** payment fields. Finance, dues and
  instalments are per order and are driven by the parent's Sales card. Each cross-sell lead
  carries its course's share.
- **Robot conditions.** The copies no longer have "Cross-sell -" in their name, so change the
  condition from *Name doesn't include "Cross-sell -"* to **Source is not "Cross Sell"**
  (the deal keeps the lead's source) on:
  - Sales pipeline, Deal Closed: Copy deal → Finance, Copy to Balance Due Pipeline, Copy to
    Current Revenue Pipeline, Copy deal → Old Leads;
  - Finance pipeline, 2nd payment collection: the instalment outbound webhook.

  The B2C Operations and Account Management copies are not conditioned.
- **Completing the order's cards.** After the parent is triggered, the app waits for the
  robots (up to about 6 minutes) and then fills the order's Finance, Balance Due, Current
  Revenue and General cards:
  - every course as a product row, and the order total;
  - the payment summary (not on Current Revenue, which records one payment);
  - fields that reached the Sales card late;
  - a note on Finance listing every course with its lead and Sales card.

  To re-run it by hand: `POST /api/staff/admin/crosssell/<lead id>/complete`.
- **Later instalments.** Finance, Balance Due, General and the parent's Sales card get the
  whole order. Each cross-sell Sales card gets its course's share. Current Revenue cards are
  left to the robots.
